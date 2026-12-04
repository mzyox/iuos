"""Four-container OT health, certificate, Saga WAL and reviewed recovery acceptance."""

from contextlib import ExitStack
from datetime import datetime, timedelta
from hashlib import sha256
import os
from unittest import skipUnless
from unittest.mock import patch

from iuos.adapters._openplc_program import program_version
from iuos.adapters.http_client import AdapterError
from iuos.engine import saga
from tests.integration.native_ot_fixture import NativeOtFixture
from tests.integration import test_native_rolling_shift as rolling
from tests.integration.test_native_station_event import Reports


@skipUnless(os.environ.get("IUOS_RUN_OT_CLOSED_LOOP") == "1", "requires the dedicated OT validation stack")
class NativeOtClosedLoop(NativeOtFixture):
    def test_station_event_is_the_only_progress_source(self):
        ticket, _, _ = self.stage(plc=False)
        self.assertEqual(self.driver._decide(ticket)["status"], "committed")
        original = self.runtime.sync_snapshot()
        row = next(r for r in original.executions.values() if r.operation_id == self.data["operations"][0])
        self.seed.set_health(self.fuxa, row.resource_id, state=1)
        live = self.runtime.sync_snapshot()
        self.assertEqual(live.resources[row.resource_id].state.value, "running")
        self.assertEqual(live.executions, original.executions)
        reports = Reports()
        reports.ids = set()
        reports.operator = rolling.NativeRollingShiftTests.erp_user(self, "Manufacturing User")
        self.addCleanup(reports.ledger, "clean")
        card = self.erp.document("GET", "Job Card", row.execution_id)
        end = max(datetime.fromisoformat(r.ends_at) for r in live.executions.values())
        start = end + timedelta(seconds=10)
        event = reports.event(card, "start", start.isoformat())
        saved = reports.send(event)
        self.assertEqual(reports.send(event), saved)
        active = self.runtime.sync_snapshot().executions[row.execution_id]
        self.assertEqual((active.state, active.actual_starts_at), ("running", start.isoformat()))
        finish = start + timedelta(seconds=75)
        self.seed.set_health(self.fuxa, row.resource_id, state=0)
        self.assertEqual(self.runtime.sync_snapshot().executions[row.execution_id], active)
        completed = reports.event(card, "complete", finish.isoformat())
        saved = reports.send(completed)
        self.assertEqual(reports.send(completed), saved)
        actual = self.runtime.sync_snapshot().executions[row.execution_id]
        self.assertEqual((actual.state, actual.completed_quantity, actual.actual_ends_at),
                         ("completed", 1, finish.isoformat()))
        cutoff = (finish + timedelta(seconds=5)).isoformat()
        _, plan, proof = self.stage(as_of=cutoff)
        self.assertEqual(proof["as_of"], cutoff)
        for op in plan["operations"]:
            if (op["order_id"], op["operation_id"]) == (row.order_id, row.operation_id):
                self.assertEqual((op["starts_at"], op["ends_at"]), (actual.actual_starts_at, actual.actual_ends_at))
            else:
                self.assertGreaterEqual(op["starts_at"], cutoff)

    def test_three_way_commit(self):
        state, _ = self.state()
        self.assertEqual(set(state["resources"]), set(self.ids))
        for key in ("order", "process", "schedule", "execution", "inventory", "telemetry", "control"):
            self.assertIsNotNone(getattr(self.ports, key))
        ticket, plan, proof = self.stage()
        self.driver._decide(ticket, authenticated=False)
        self.assertEqual(self.rows(), self.original)
        result = self.driver._decide(ticket)
        self.assertEqual(result["status"], "committed", result["decision_note"])
        tx = self.check_wal(ticket, ("committed",) * 3)
        self.assertEqual([r["adapter"] for r in result["receipts"]], ["schedule", "execution", "control"])
        self.assertTrue(all(step.receipt.before_versions and step.receipt.after_versions for step in tx.steps))
        source, package, runtime, registers = self.project()
        self.assertEqual((runtime, registers), self.baseline[2:])
        self.assertEqual(source, proof["structured_text"])
        self.assertEqual(sha256(source.encode()).hexdigest(), proof["st_sha256"])
        self.assertEqual(set(tx.steps[-1].receipt.after_versions.values()), {program_version(source, package)})
        rows = self.rows()
        expected = {(op["order_id"], op["operation_id"]): op for op in plan["operations"]}
        self.assertEqual([len(records) for records in rows], [len(expected)] * 2)
        for allocations in rows:
            for row in allocations.values():
                op = expected[row.order_id, row.operation_id]
                resources = row.resource_ids if hasattr(row, "resource_ids") else (row.resource_id,)
                self.assertEqual((list(resources), row.starts_at, row.ends_at),
                                 (op["resource_ids"], op["starts_at"], op["ends_at"]))
        times = [self.state()[1] for _ in range(3)]
        print(f"OT A: {tx.tx_id}, independent PLC version {program_version(source, package)}, /state {times}", flush=True)
        self.assertLess(max(times), 2.0)

    def test_plc_failure_compensates_in_reverse(self):
        ticket, _, _ = self.stage()
        evidence = []

        def fail_compile(source, prior):
            tx = self.check_wal(ticket, ("committed", "committed", "running"))
            self.assertTrue(all(step.receipt is not None for step in tx.steps))
            for before, during in zip(self.original, self.rows(), strict=True):
                self.assertNotEqual(before, during)
            raise AdapterError("Validation compiler offline after APS and MES read-back")

        def track(port, name):
            original = port.compensate
            def record(receipt, **options):
                evidence.append(name)
                return original(receipt, **options)
            return record

        with ExitStack() as stack:
            stack.enter_context(patch.object(self.control._program, "compile", side_effect=fail_compile))
            for name in ("schedule", "execution"):
                port = getattr(self.ports, name)
                stack.enter_context(patch.object(port, "compensate", side_effect=track(port, name)))
            result = self.driver._decide(ticket)
        self.assertEqual(result["status"], "rolled_back", result["decision_note"])
        tx = self.check_wal(ticket, ("rolled_back",) * 3)
        self.assertIn("compiler offline", tx.steps[-1].error)
        self.assertEqual(evidence, ["execution", "schedule"])
        self.assertEqual((self.rows(), self.project()), (self.original, self.baseline))
        print(f"OT B: {tx.tx_id}, verified Job Card then APS compensation", flush=True)

    def test_concurrent_project_and_mes_edits_require_review(self):
        ticket, _, _ = self.stage()
        read_back = saga._check_program
        observed = {}

        def external_edit(control, ids, receipt):
            tx = self.check_wal(ticket, ("committed", "committed", "running"))
            self.assertEqual(tx.steps[-1].receipt, receipt)
            read_back(control, ids, receipt)
            # A separate edit to a draft Job Card and an idle virtual PLC project.
            # Leave the subsequent read-back and every compensation path unmodified.
            name = next(iter(tx.steps[1].receipt.compensation["cards"]))
            card = self.erp.document("GET", "Job Card", name)
            self.erp.document("PUT", "Job Card", name, {"modified": card["modified"],
                                                       "custom_iuos_process_version": "operator-review"})
            client = control._program
            source = "PROGRAM ReviewedIdle\nVAR Idle : BOOL; END_VAR\nIdle := FALSE;\nEND_PROGRAM\n"
            package = client.compile(source, self.baseline[1])
            client.upload(client.authenticate(), source, package, True)
            observed.update(name=name, version=program_version(source, package))
            read_back(control, ids, receipt)

        with patch.object(saga, "_check_program", side_effect=external_edit):
            result = self.driver._decide(ticket)
        self.assertEqual(result["status"], "recovery_required", result["decision_note"])
        tx = self.check_wal(ticket, ("rolled_back", "recovery_required", "recovery_required"))
        self.assertIn("changed before compensation", tx.steps[1].error)
        self.assertIn("changed before compensation", tx.steps[2].error)
        baseline = program_version(*self.baseline[:2])
        pending = self.tool("iuos_stage_recovery", tx_id=tx.tx_id, reconcile_records=True, reconcile_control=True)
        self.assertEqual(pending["status"], "pending")
        self.assertNotEqual(ticket, pending["approval_id"])
        review, = pending["control_reconciliation"].values()
        self.assertEqual((review["observed"], review["restore"], review["runtime"]),
                         (observed["version"], baseline, "RUNNING"))
        field = "custom_iuos_process_version"
        card = pending["record_reconciliation"]["execution"][observed["name"]]
        self.assertEqual(card["current"][field], "operator-review")
        self.assertEqual(card["restore"][field], tx.steps[1].receipt.compensation["cards"][observed["name"]][field])
        self.driver._decide(pending["approval_id"], authenticated=False)
        self.assertEqual(program_version(*self.project()[:2]), observed["version"])
        self.assertEqual(self.erp.document("GET", "Job Card", observed["name"])[field], "operator-review")
        restored = self.driver._decide(pending["approval_id"])
        self.assertEqual(restored["status"], "rolled_back", restored["decision_note"])
        self.check_wal(ticket, ("rolled_back",) * 3)
        self.assertEqual((self.rows(), self.project()), (self.original, self.baseline))
        self.assertTrue(self.tool("iuos_audit_trace", limit=12)["chain_valid"])
        print(f"OT C: {tx.tx_id}, reviewed recovery {pending['approval_id']} restored {baseline}", flush=True)

    def test_scada_faults_block_pending_dispatch_without_changing_actuals(self):
        initial, plan, _ = self.stage(plc=False)
        self.assertEqual(self.driver._decide(initial)["status"], "committed")
        target = next(op["resource_ids"][0] for op in plan["operations"]
                      if op["operation_id"] == self.data["operations"][0])
        records = self.rows()
        for kind in ("stopped", "hot", "stale"):
            with self.subTest(kind=kind):
                ticket, proposed, _ = self.stage()
                self.assertIn(target, {r for op in proposed["operations"] for r in op["resource_ids"]})
                try:
                    self._fault(kind, target)
                    diagnosis = self.tool("iuos_diagnose")
                    faults = [r for r in diagnosis["allocation_faults"] if r["resource_id"] == target]
                    self.assertTrue(faults, diagnosis)
                    self.assertTrue(all(r["overheated"] == (kind == "hot") and r["stale"] == (kind == "stale")
                                        for r in faults))
                    state, _ = self.state()
                    self.assertEqual(state["diagnostics"]["allocation_faults"], diagnosis["allocation_faults"])
                    denied = self.driver._decide(ticket)
                    self.assertEqual(denied["status"], "rolled_back", denied["decision_note"])
                    self.assertIn(target, denied["decision_note"])
                    self.assertIsNone(denied["tx_id"])
                    with self.assertRaises(KeyError):
                        self.wal.get_transaction("saga-" + ticket)
                    _, detour, proof = self.stage()
                    self.assertIn(target, proof["standby_resources"])
                    self.assertTrue(all(target not in op["resource_ids"] for op in detour["operations"]))
                    self.assertEqual(self.rows(), records)
                finally:
                    if kind == "stale":
                        self.seed.set_polling(self.fuxa, target, enabled=True)
                    self.seed.set_health(self.fuxa, target, state=0, spindle_temp_c=0, alarm_code=0)

    def _fault(self, kind, resource):
        if kind != "stale":
            self.seed.set_health(self.fuxa, resource, state=2 if kind == "stopped" else 0,
                                 spindle_temp_c=self.runtime.config.max_spindle_temp_c + 5 if kind == "hot" else 0,
                                 alarm_code=1)
            return
        self.seed.set_polling(self.fuxa, resource, enabled=False)
        rows = self.fuxa.read_telemetry()
        self.assertEqual({r.resource_id for r in rows if r.measurements.get("stale")}, {resource})
