"""Exercise durable approval history across independent native Ring-0 instances."""

from dataclasses import replace
from pathlib import Path
from contextlib import closing
from tempfile import TemporaryDirectory
import sqlite3
import unittest
from unittest.mock import patch

from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.domain import ApprovalStatus
from iuos.engine import solve_schedule, verify_plan
from iuos.ring0 import Ring0Error
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start


class ApprovalHistoryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(snapshots_at_shift_start())
        root = Path(__file__).resolve().parents[2]
        temp = self.enterContext(TemporaryDirectory(dir=root / ".tmp"))
        self.config = replace(load_config(root / "iuos.toml.example"), state_dir=Path(temp))
        self.adapters = build_fake_bundle()

    def runtime(self):
        runtime = build_runtime(self.config, adapters=self.adapters)
        self.addCleanup(runtime.close)
        return runtime

    def stage(self, runtime):
        graph = runtime.sync_snapshot()
        coordinator = runtime.coordinator
        plan = coordinator.register_plan(solve_schedule(graph, ["ORD-A"]))
        cert = coordinator.register_cert(verify_plan(plan, graph, include_plc_codegen=True))
        return coordinator.stage_dispatch(plan.plan_id, cert.cert_id)

    def test_restart_retains_receipts_and_chain_and_retires_old_token(self):
        first = self.runtime()
        pending = self.stage(first)
        committed = first.coordinator.decide(self.stage(first).approval_id, True, "operator")
        self.assertEqual(committed.status, ApprovalStatus.COMMITTED, committed.decision_note)
        before = first.ring0.list_audit()
        first.close()
        second = self.runtime()
        self.assertEqual(second.coordinator.get_ticket(committed.approval_id), committed)
        self.assertEqual(second.coordinator.get_ticket(pending.approval_id).status, ApprovalStatus.EXPIRED)
        self.assertEqual(second.ring0.list_audit()[:-1], before)
        self.assertEqual(second.ring0.list_audit()[-1].prev_hash, before[-1].entry_hash)
        self.assertTrue(second.ring0.verify_audit_chain())

    def test_modified_persisted_audit_refuses_startup(self):
        first = self.runtime()
        self.stage(first)
        db_path = first.wal_store.db_path
        first.close()
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.execute("UPDATE approval_events SET audit_json = json_set(audit_json, '$.actor', 'changed')")
        with self.assertRaisesRegex(Ring0Error, "audit"):
            self.runtime()

    def test_one_runtime_owns_a_state_directory_at_a_time(self):
        self.runtime()
        with self.assertRaisesRegex(RuntimeError, "already in use"):
            self.runtime()

    def test_modified_historical_ticket_refuses_startup(self):
        first = self.runtime()
        staged = self.stage(first)
        first.coordinator.decide(staged.approval_id, False, "operator")
        db_path = first.wal_store.db_path
        first.close()
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.execute("""UPDATE approval_events SET ticket_json =
                               json_set(ticket_json, '$.reason', 'changed') WHERE seq = 1""")
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            self.runtime()

    def test_crash_between_saga_commit_and_resolution_uses_durable_receipts(self):
        first = self.runtime()
        staged = self.stage(first)
        with patch.object(first.coordinator, "_finish", side_effect=OSError("disk failure")):
            with self.assertRaisesRegex(OSError, "disk failure"):
                first.coordinator.decide(staged.approval_id, True, "operator")
        first.close()
        second = self.runtime()
        ticket = second.coordinator.get_ticket(staged.approval_id)
        self.assertEqual(ticket.status, ApprovalStatus.COMMITTED)
        self.assertTrue(ticket.receipts)
        self.assertEqual(second.ring0.list_audit()[-2].actor, "operator")

    def test_unrecorded_decision_never_starts_an_external_write(self):
        runtime = self.runtime()
        staged = self.stage(runtime)
        events = self.adapters.schedule.events
        events.clear()
        with patch.object(runtime.coordinator.history, "record", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                runtime.coordinator.decide(staged.approval_id, True, "operator")
        with self.assertRaisesRegex(ValueError, "already resolved"):
            runtime.coordinator.decide(staged.approval_id, True, "operator")
        self.assertFalse(any(event.endswith(".write") for event in events))
        runtime.close()
        self.assertEqual(self.runtime().coordinator.get_ticket(staged.approval_id).status, ApprovalStatus.EXPIRED)
