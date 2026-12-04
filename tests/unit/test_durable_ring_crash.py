"""A.3 process exits use disposable owners with independent, local fake effects only."""

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from iuos.domain import ApprovalStatus, SagaStatus, sha256_hex
from iuos.engine import SagaWalStore, solve_schedule, sync_semantic_graph, verify_plan
from iuos.engine import saga
from iuos.engine._approval_history import ApprovalHistory
from iuos.engine.approval import ApprovalCoordinator
from iuos.ring0 import Ring0Error, RustRing0Bridge
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start


_CRASH = 83
_CUTS = {
    "before_intent": ("not_attempted", ()),
    "after_intent": ("unknown", ()),
    "after_remote_commit": ("unknown", ("write",)),
    "after_readback": ("acknowledged", ("write",)),
    "before_compensation": ("unknown", ("write",)),
    "after_compensation": ("unknown", ("write", "compensate")),
    "after_inverse_outcome": ("restored", ("write", "compensate")),
}


@contextmanager
def _session(root):
    db = root / "kernel.db"
    ports = build_fake_bundle()
    with snapshots_at_shift_start(), RustRing0Bridge() as ring, closing(ApprovalHistory(db)) as history:
        yield ApprovalCoordinator(ports, ring, SagaWalStore(db), "plant", history=history)


def _stage(app):
    graph = sync_semantic_graph("plant", app.adapters)
    plan = app.register_plan(solve_schedule(graph, ["ORD-A"]))
    cert = app.register_cert(verify_plan(plan, graph))
    return app.stage_dispatch(plan.plan_id, cert.cert_id)


def _effect(root, action, receipt):
    # Fake receiver commits a separate SQLite fact before returning a response. Store no credential.
    with closing(sqlite3.connect(root/"receiver.db")) as c, c:
        c.execute("PRAGMA synchronous=FULL")
        c.execute("INSERT INTO effects VALUES (?,?)", (action, sha256_hex(receipt)))


def _install_breakpoints(app, root, phase):
    wal, port = app.wal_store, app.adapters.schedule
    update, write, undo = wal.update, port.write_allocations, port.compensate
    check = saga._check_rows

    def save(*args, **kwargs):
        event = kwargs.get("event") or {}
        is_first = event.get("kind") == "intent" and event["direction"] == "write" and event["step_id"] == "schedule"
        if is_first and phase == "before_intent":
            os._exit(_CRASH)
        result = update(*args, **kwargs)
        if is_first and phase == "after_intent":
            os._exit(_CRASH)
        if event.get("outcome") == "restored" and phase == "after_inverse_outcome":
            os._exit(_CRASH)
        return result

    def apply(*args):
        receipt = write(*args)
        _effect(root, "write", receipt)
        if phase == "after_remote_commit":
            os._exit(_CRASH)
        return receipt

    def read_back(*args):
        check(*args)
        if phase == "after_readback":
            os._exit(_CRASH)

    def compensate(*args):
        if phase == "before_compensation":
            os._exit(_CRASH)
        receipt = undo(*args)
        _effect(root, "compensate", receipt)
        if phase == "after_compensation":
            os._exit(_CRASH)
        return receipt

    wal.update = save
    port.write_allocations, port.compensate = apply, compensate
    saga._check_rows = read_back
    app.adapters.execution.fail_write = True


def _child(root, phase):
    if (phase not in (*_CUTS, "contender") or not root.name.startswith("ring-crash-")
            or int((root/"parent").read_text()) != os.getppid()):
        raise RuntimeError("Fault injection requires a disposable test child")
    if phase == "contender":
        try:
            with _session(root):
                raise AssertionError("Second writer admitted")
        except RuntimeError as exc:
            if "already in use" not in str(exc):
                raise
            return
    with _session(root) as app:
        ticket = _stage(app)
        _install_breakpoints(app, root, phase)
        app.decide(ticket.approval_id, True, "test-operator")
    raise AssertionError("The requested crash point was never reached")


def _effects(root):
    with closing(sqlite3.connect(root/"receiver.db")) as c:
        return tuple(r[0] for r in c.execute("SELECT action FROM effects ORDER BY rowid"))


def _inject(root, phase):
    with closing(sqlite3.connect(root/"receiver.db")) as c, c:
        c.execute("CREATE TABLE effects(action TEXT NOT NULL, digest TEXT NOT NULL)")
    (root/"parent").write_text(str(os.getpid()))
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(str(p) for p in sys.path if p))
    executable = sys.executable
    if os.name == "nt" and sys.prefix != sys.base_prefix:
        # Match multiprocessing on Windows. The venv redirector would otherwise become the parent.
        executable = sys._base_executable
        env["__PYVENV_LAUNCHER__"] = sys.executable
    child = subprocess.run([executable, "-P", "-B", str(Path(__file__).resolve()), "--child", str(root), phase],
                           env=env, capture_output=True)
    if child.returncode != (0 if phase == "contender" else _CRASH):
        raise AssertionError(f"Unexpected child status {child.returncode}: {child.stderr.decode(errors='replace')[-900:]}")


class DurableCrashMatrix(TestCase):
    def check_reboot(self, root, phase, expected):
        with _session(root) as app:
            report, = app.startup_reconciliation
            self.assertFalse(report["orphan"])
            ticket = app.get_ticket(report["approval_id"])
            self.assertEqual(ticket.status, ApprovalStatus.RECOVERY_REQUIRED)
            self.assertEqual(ticket.tx_id, report["tx_id"])
            self.assertNotIn(app.wal_store.get_transaction(ticket.tx_id).status,
                             (SagaStatus.ROLLED_BACK, SagaStatus.COMMITTED))
            step = report["steps"][0]
            self.assertEqual(step["outcome"], expected)
            self.assertEqual(tuple(report["unknown_steps"]), ("schedule",) if expected == "unknown" else ())
            if expected != "not_attempted":
                self.assertTrue(step["idempotency_digest"] and step["payload_digest"])
                inverse = "compensation" in phase or "inverse" in phase
                self.assertEqual(step["direction"], "compensate" if inverse else "write")
            with self.assertRaisesRegex(ValueError, "already resolved"):
                app.decide(ticket.approval_id, True, "test-operator")
            with self.assertRaisesRegex(ValueError, "reconciliation"):
                _stage(app)
            self.assertFalse(any(event.endswith((".write", ".compensate")) for event in app.adapters.schedule.events))
            self.assertTrue(app.ring0.verify_audit_chain())
            self.assertFalse(app.ring0.lease_status())
            return app.ring0.list_audit(), report

    def test_competing_process_cannot_retire_the_active_decision(self):
        with TemporaryDirectory(prefix="ring-crash-") as directory:
            root = Path(directory)
            with _session(root) as app:
                ticket = _stage(app)
                _inject(root, "contender")
                self.assertEqual(app.get_ticket(ticket.approval_id), ticket)
                self.assertEqual(_effects(root), ())
                self.assertEqual(app.decide(ticket.approval_id, False, "planner").status, ApprovalStatus.REJECTED)
                self.assertTrue(app.ring0.verify_audit_chain())

    def test_broken_journal_or_audit_fails_closed(self):
        for sql in ("DELETE FROM saga_journal WHERE seq=(SELECT MAX(seq) FROM saga_journal)",
                    "UPDATE saga_journal SET event_json='{}' WHERE seq=2",
                    "DELETE FROM approval_events WHERE seq=(SELECT MAX(seq) FROM approval_events)",
                    "UPDATE approval_events SET audit_json=json_set(audit_json,'$.actor','changed') WHERE seq=2"):
            with self.subTest(sql=sql), TemporaryDirectory(prefix="ring-crash-") as directory:
                root = Path(directory)
                with _session(root) as app:
                    ticket = _stage(app)
                    self.assertEqual(app.decide(ticket.approval_id, True, "planner").status, ApprovalStatus.COMMITTED)
                with closing(sqlite3.connect(root/"kernel.db")) as c, c:
                    self.assertEqual(c.execute(sql).rowcount, 1)
                with self.assertRaises((ValueError, Ring0Error)):
                    with _session(root):
                        self.fail("Damaged storage was accepted")

    def test_disposable_process_recovery_boundaries(self):
        for phase, (expected, effects) in _CUTS.items():
            with self.subTest(phase=phase), TemporaryDirectory(prefix="ring-crash-") as folder:
                root = Path(folder)
                _inject(root, phase)
                self.assertEqual(_effects(root), effects)
                with closing(sqlite3.connect(root/"kernel.db")) as c:
                    envelope, = c.execute("SELECT envelope FROM ring0_state").fetchone()
                    body = json.loads(envelope)["body"]
                    self.assertEqual(len(body["consumed"]), 1)
                    self.assertGreater(body["epoch"], 0)
                before = self.check_reboot(root, phase, expected)
                self.assertEqual(self.check_reboot(root, phase, expected), before)
                self.assertEqual(_effects(root), effects)


if __name__ == "__main__" and len(sys.argv) == 4 and sys.argv[1] == "--child":
    _child(Path(sys.argv[2]), sys.argv[3])
