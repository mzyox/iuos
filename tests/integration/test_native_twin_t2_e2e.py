"""Real MES evidence, signed three-domain Saga and reverse restoration in the validation plant."""

from dataclasses import replace
from datetime import UTC, datetime
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
from time import perf_counter
from unittest import TestCase, skipUnless
from unittest.mock import patch

from iuos.app.config import load_config
from southbound_bridge.server import create_server
from tests.integration import test_native_stack_e2e as native
from tests.integration import test_native_southbound_conformance as t1
from tests.integration.twin_baseline import assert_clean
from tests.integration.southbound_material_fixture import multiwarehouse
from tests.integration.southbound_native_fixtures import discrete_order


ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / ".tmp/t2"
KEY_NAME = "IUOS_T2_WORKSTATION_LINK_KEY"


def recover_interrupted(driver, approval_id):
    tx_id = "saga-" + approval_id
    try:
        tx = driver.runtime.wal_store.get_transaction(tx_id)
    except KeyError:
        return
    if tx.status == "rolled_back":
        return
    tickets = driver._request("GET", "/api/v1/approvals")[1]
    pending = next((item for item in tickets if item["status"] == "pending" and item["tx_id"] == tx_id), None)
    review = pending or driver._tool("iuos_stage_recovery", tx_id=tx_id)
    restored = driver._decide(review["approval_id"])
    driver.assertEqual(restored["status"], "rolled_back", restored["decision_note"])


@skipUnless(os.environ.get("IUOS_RUN_TWIN_T2_E2E") == "1", "requires dedicated local four-product validation stack")
class NativeTwinT2(TestCase):
    connect = t1.NativeSouthboundConformance.connect
    evidence = t1.NativeSouthboundConformance.evidence

    def setUp(self):
        # Both profiles share the same FUXA project, OpenPLC and Bin baseline.
        OUTPUT.mkdir(parents=True, exist_ok=True)
        lease = sqlite3.connect(OUTPUT / "native-test-owner.sqlite3", timeout=600)
        self.addCleanup(lease.close)
        lease.execute("BEGIN EXCLUSIVE")

    def start_twin(self, config):
        OUTPUT.mkdir(parents=True, exist_ok=True)
        self.assertEqual(config.raw_config["runtime"]["compose_project"], "iuos-auto-validation")
        self.enterContext(patch.dict(os.environ, {KEY_NAME: token_urlsafe(48)}))
        temp = self.enterContext(TemporaryDirectory(dir=OUTPUT))
        raw = config.raw_config
        settings = dict(raw.get("southbound", {}), dispatch_key_env=KEY_NAME, environment_mode="validation",
                        validation_probe=True)
        bridge_config = replace(config, raw_config={**raw, "southbound": settings})
        server = self.enterContext(create_server(bridge_config, ledger_path=Path(temp) / "bridge.sqlite3"))
        self.assertEqual(server.bridge.environment_mode, "validation")
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        driver = native.NativeStackE2E()
        driver.config_override = replace(config, raw_config={**raw, "southbound": {
            **settings, "adapter_url": server.bridge.callback_url}})
        self.addCleanup(driver.doCleanups)
        driver.setUp()
        return driver, server

    def test_automotive(self):
        from tests.integration.twin_automotive import run_automotive
        run_automotive(self)

    def test_discrete(self):
        path = t1.OT
        self.connect(path, "plant.default.discrete")
        self.addCleanup(assert_clean, self)
        before = self.evidence()
        self.addCleanup(lambda: self.assertEqual(self.evidence(), before, "Discrete plant baseline changed"))
        order = discrete_order(self)
        config, _ = multiwarehouse(self, load_config(path), order)
        anchor = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        config = replace(config, raw_config={**config.raw_config, "runtime": {
            **config.raw_config["runtime"], "shift_started_at": anchor}})
        driver, server = self.start_twin(config)
        read = driver._request
        started = perf_counter()
        _, state = read("GET", "/api/v1/state")
        elapsed = perf_counter() - started
        self.assertFalse(state["snapshot_cached"])
        _, live = read("GET", "/api/v1/twin/live")
        self.assertTrue(live["state"]["control"])
        self.assertTrue(live["state"]["telemetry"])
        self.assertIn(order, state["orders"])
        print(f"Discrete uncached state {elapsed:.3f}s", flush=True)
        plan, proof = driver._plan_and_verify(order)
        ticket = driver._tool("iuos_stage_dispatch", plan_id=plan["plan_id"], cert_id=proof["cert_id"])
        self.assertEqual((ticket["snapshot_id"], proof["snapshot_id"]), (plan["snapshot_id"], plan["snapshot_id"]))
        driver._decide(ticket["approval_id"], authenticated=False)
        before_rows = driver._rows(order)
        before_control = {r.resource_id:r.program_version for r in server.bridge.source.adapters.control.read_control()}
        observed = self.exercise_saga(driver, server, order, ticket, before_rows, before_control)
        self.assertEqual(driver._rows(order), before_rows)
        self.assertEqual({r.resource_id:r.program_version for r in server.bridge.source.adapters.control.read_control()},
                         before_control)
        self.assertFalse(server.bridge.ledger.unresolved())
        self.assertTrue(driver.runtime.ring0.verify_audit_chain())
        self.assertLess(elapsed, 2.0)
        result = dict(plant=self.plant, snapshot_id=plan["snapshot_id"], approval_id=ticket["approval_id"],
                      uncached_state_s=elapsed, **observed)
        (OUTPUT / "discrete.json").write_text(json.dumps(result, indent=2), encoding="utf-8")

    def exercise_saga(self, driver, server, order, ticket, before_rows, before_control, *, observe=None):
        wal = driver.runtime.wal_store
        self.addCleanup(recover_interrupted, driver, ticket["approval_id"])
        update = wal.update
        def interrupt_final_marker(tx, *args, **kwargs):
            if tx.status.value == "committed":
                # All three successful native commits and read-backs are already durable.
                raise OSError("Validation interruption before recording the aggregate completion marker")
            return update(tx, *args, **kwargs)
        with patch.object(wal, "update", side_effect=interrupt_final_marker):
            outcome = driver._decide(ticket["approval_id"])
        tx = wal.get_transaction(outcome["tx_id"])
        detail = [(s.adapter, s.status.value, s.error) for s in tx.steps]
        self.assertEqual(outcome["status"], "recovery_required", detail)
        recovery = driver._tool("iuos_stage_recovery", tx_id=tx.tx_id)
        try:
            driver._decide(recovery["approval_id"], authenticated=False)
            self.assertEqual([(s.adapter, s.status.value) for s in tx.steps],
                             [(k, "committed") for k in ("schedule", "execution", "control")], detail)
            ports = server.bridge.source.adapters
            rows = (ports.schedule.read_allocations([order]), ports.execution.read_executions([order]))
            self.assertTrue(all(rows))
            for previous, current in zip(before_rows, rows, strict=True):
                self.assertNotEqual(list(previous.values()), list(current))
            versions = {r.resource_id:r.program_version for r in ports.control.read_control()}
            self.assertNotEqual(versions, before_control)
            self.assertEqual(versions, dict(tx.steps[-1].receipt.after_versions))
            evidence = dict(allocations=len(rows[0]), executions=len(rows[1]), control=versions)
            if observe:
                observe()
        finally:
            restored = driver._decide(recovery["approval_id"])
            self.assertEqual(restored["status"], "rolled_back", restored["decision_note"])
        self.assertTrue(all(s.status.value == "rolled_back" for s in wal.get_transaction(tx.tx_id).steps))
        with server.bridge.ledger.db() as db:
            reversed_ids = [json.loads(row[0])["target"] for row in db.execute(
                "SELECT data FROM requests WHERE kind='compensation' ORDER BY rowid")]
        self.assertEqual(reversed_ids, ["control", "execution", "schedule"])
        return dict(independent_readback=evidence, compensation_order=reversed_ids, tx_id=tx.tx_id,
                    recovery_approval_id=recovery["approval_id"], durable_steps=detail)
