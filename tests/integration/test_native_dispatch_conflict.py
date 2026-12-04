"""Place a committed ERPNext start between the final GET and the real delete POST."""

from dataclasses import replace
from datetime import datetime, timedelta
import os
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

from deploy.bootstrap.reset_shift import _dispatch_keys, reset_dispatches
from deploy.bootstrap.seed_config import load_seed_config
from iuos.adapters.shift_dispatch import build_shift_adapters
from iuos.adapters.shift_erp import erp_client
from iuos.adapters.erpnext_dispatch import DOCTYPE
from iuos.adapters.http_client import AdapterError
from iuos.app.config import read_adapter_credentials
from iuos.domain import ExecutionRecord, sha256_hex
from iuos.domain.source_schema import COLUMNS
from iuos.engine.flow_dispatch import shift_anchor
from tests.integration import test_native_stack_e2e as native


ROOT = Path(__file__).resolve().parents[2]


@skipUnless(os.environ.get("IUOS_RUN_DISPATCH_CONFLICT") == "1", "requires the dedicated validation plant")
class NativeDispatchConflictTests(TestCase):
    def setUp(self):
        self.driver = native.NativeStackE2E()
        self.addCleanup(self.driver.doCleanups)
        self.driver.setUp()
        runtime = self.driver.runtime
        self.assertEqual(runtime.config.raw_config["runtime"]["compose_project"], "iuos-auto-validation")
        self.assertEqual(runtime.config.planning_model, "automotive-sequence")
        self.plant = runtime.config.plant_namespace
        config_path = Path(os.environ.get("IUOS_NATIVE_INTEGRATION_CONFIG", ROOT / "iuos.toml"))
        config, credentials = load_seed_config(config_path)
        self.operator = erp_client(config["erpnext"], credentials["erpnext"])
        self.aps, self.mes = runtime.adapters.schedule, runtime.adapters.execution
        self.assertEqual(_dispatch_keys(self.operator, self.aps, self.plant), ([], []),
                         "Run after the validation shift has been reset")
        scene = runtime.source.read()
        self.other_aps = build_shift_adapters(runtime.config.raw_config, read_adapter_credentials(runtime.config),
                                                   self.plant).schedule
        self.other_aps.configure_resources({f"{self.plant}:{line}": line for line in scene["lines"]},
                                           shift_start=scene["shift_start"], plant_timezone=scene["timezone"])
        units = {v["id"]: v for v in scene[COLUMNS["units"]]}
        keep, removed = units["V01"], units["V03"]
        self.order = keep["order"]
        self.assertEqual((removed["order"], keep["initial"], removed["initial"]),
                         (self.order, "painted", "painted"))
        anchor = shift_anchor(scene)
        def fixture(unit, offset):
            operation = "A/" + unit["id"]
            identifier = "execution-" + sha256_hex((self.order, operation))
            return ExecutionRecord(identifier, self.order, operation, "scheduled", 0, "A", "fixture-process",
                                   (anchor + timedelta(seconds=offset)).isoformat(),
                                   (anchor + timedelta(seconds=offset + 150)).isoformat(), unit["id"])
        self.keep, self.removed = fixture(keep, 0), fixture(removed, 180)
        self.removed_name = sha256_hex((self.plant, self.removed.execution_id))
        self.addCleanup(self.clean_dispatches)
        self.write(self.keep, self.removed)
        # The replacement demand omits V03. Keep its real ERPNext sales-order line
        # so another request can legitimately report the previously approved dispatch.
        order = next(o for o in scene["orders"] if o["id"] == self.order)
        reduced = {**scene, COLUMNS["units"]: [keep], "orders": [{**order, "quantity": 1}]}
        self.enterContext(patch.object(runtime.source, "read", return_value=reduced))

    def clean_dispatches(self):
        jobs, allocations = _dispatch_keys(self.operator, self.aps, self.plant)
        self.assertTrue(set(jobs) <= {sha256_hex((self.plant, r.execution_id)) for r in (self.keep, self.removed)})
        key = "allocation-" + sha256_hex((self.order, self.keep.operation_id))
        self.assertTrue(set(allocations) <= {key, f"{self.plant}:{key}"})
        reset_dispatches(self.operator, self.aps, self.plant)
        self.assertEqual(_dispatch_keys(self.operator, self.aps, self.plant), ([], []))

    def write(self, *records):
        return self.mes.write_executions(records, self.mes.read_versions([self.order]))

    def test_scheduled_delete_and_compensating_recreation(self):
        receipt = self.write(self.keep)
        self.assertEqual(self.mes.read_executions([self.order]), (self.keep,))
        self.mes.compensate(receipt)
        self.mes.compensate(receipt)
        self.assertCountEqual(self.mes.read_executions([self.order]), (self.keep, self.removed))
        print("ERPNext removed scheduled V03, then restored it with identical fields; retry was idempotent.", flush=True)

    def test_changed_version_on_scheduled_document_blocks_delete(self):
        before = self.operator.document("GET", DOCTYPE, self.removed_name)
        changed = self.operator.document("PUT", DOCTYPE, self.removed_name,
                                         {"modified": before["modified"], "process_version": "revised-scheduled"})
        self.assertEqual(changed["state"], "scheduled")
        self.assertNotEqual(changed["modified"], before["modified"])
        current = self.operator.document("GET", DOCTYPE, self.removed_name)
        with self.assertRaises(AdapterError) as rejected:
            self.operator.request("POST", "/api/method/iuos_mes.api.delete_scheduled",
                                  body={"name": self.removed_name, "plant_namespace": self.plant,
                                        "modified": before["modified"]})
        self.assertEqual(rejected.exception.status, 409)
        self.assertEqual(self.operator.document("GET", DOCTYPE, self.removed_name), current)
        print("ERPNext returned HTTP 409 for a stale modified on a still-scheduled dispatch.", flush=True)

    def race(self, external_aps_edit):
        tool = self.driver._tool
        plan = tool("iuos_plan_schedule")
        proof = tool("iuos_verify_plan", plan_id=plan["plan_id"])
        self.assertEqual((proof["verified"], proof["smt_status"]), (True, "UNSAT"))
        ticket = tool("iuos_stage_dispatch", plan_id=plan["plan_id"], cert_id=proof["cert_id"])
        original_request = self.mes._erp.request
        evidence = {}

        def request(method, path, **kwargs):
            if method != "POST" or not path.endswith(".delete_scheduled"):
                return original_request(method, path, **kwargs)
            self.assertFalse(evidence, "Exactly one removed dispatch should reach DELETE")
            body = kwargs["body"]
            self.assertEqual(body["name"], self.removed_name)
            before = self.operator.document("GET", DOCTYPE, self.removed_name)
            self.assertEqual((before["state"], before["modified"]), ("scheduled", body["modified"]))
            allocation, = self.aps.read_allocations([self.order])
            self.assertEqual(allocation.operation_id, self.keep.operation_id)
            if external_aps_edit:
                def later(stamp):
                    return (datetime.fromisoformat(stamp) + timedelta(minutes=7)).isoformat()
                changed = replace(allocation, starts_at=later(allocation.starts_at), ends_at=later(allocation.ends_at),
                                  start_min=allocation.start_min + 7, end_min=allocation.end_min + 7)
                self.other_aps.write_allocations((changed,), self.other_aps.read_versions([self.order]))
                self.assertEqual(self.aps.read_allocations([self.order]), (changed,))
                evidence["external"] = changed
            self.operator.request("POST", "/api/method/iuos_mes.api.transition", body={
                "name": before["name"], "modified": before["modified"], "action": "start",
                "occurred_at": self.removed.starts_at,
            })
            actual = self.operator.document("GET", DOCTYPE, self.removed_name)
            self.assertEqual((actual["state"], actual["actual_starts_at"]), ("running", self.removed.starts_at))
            self.assertNotEqual(actual["modified"], before["modified"])
            evidence["actual"] = actual
            try:
                return original_request(method, path, **kwargs)
            except AdapterError as exc:
                evidence["status"] = exc.status
                raise

        with patch.object(self.mes._erp, "request", request):
            outcome = self.driver._decide(ticket["approval_id"])
        self.assertEqual(evidence.get("status"), 409, outcome)
        self.assertEqual(self.operator.document("GET", DOCTYPE, self.removed_name), evidence["actual"])
        self.assertIn(self.keep, self.mes.read_executions([self.order]))
        tx = self.driver.runtime.wal_store.get_transaction(outcome["tx_id"])
        self.assertEqual(tx.status.value, outcome["status"])
        self.assertEqual(tx.steps[1].status.value, "rolled_back")
        self.assertIn("changed before deletion", tx.steps[1].error)
        print(f"scheduled -> ERPNext committed running -> stale delete HTTP 409. APS {tx.steps[0].status.value}; "
              f"MES {tx.steps[1].status.value}; Ring-0 {outcome['status']}, {tx.tx_id}", flush=True)
        return outcome, evidence

    def test_concurrent_real_start_preserves_actual_and_rolls_back_aps(self):
        outcome, _ = self.race(external_aps_edit=False)
        self.assertEqual(outcome["status"], "rolled_back")
        self.assertFalse(self.aps.read_allocations([self.order]))

    def test_external_aps_edit_requires_reviewed_ring0_recovery(self):
        outcome, evidence = self.race(external_aps_edit=True)
        self.assertEqual(outcome["status"], "recovery_required")
        self.assertEqual(self.aps.read_allocations([self.order]), (evidence["external"],))
        ticket = self.driver._tool("iuos_stage_recovery", tx_id=outcome["tx_id"], reconcile_records=True)
        self.assertTrue(ticket["record_reconciliation"])
        recovered = self.driver._decide(ticket["approval_id"])
        self.assertEqual(recovered["status"], "rolled_back", recovered["decision_note"])
        self.assertFalse(self.aps.read_allocations([self.order]))
        self.assertEqual(self.operator.document("GET", DOCTYPE, self.removed_name), evidence["actual"])
        print("Reviewed Ring-0 recovery removed the externally edited allocation and preserved the ERPNext start.",
              flush=True)
