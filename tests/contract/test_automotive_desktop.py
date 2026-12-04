"""Exercise the cockpit and agent tool surface in the automotive profile."""

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.fakes.industrial import build_fake_bundle
from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.app.agent_api import catalog_payload
from iuos.app.http_api import _health, _state
from iuos.app.mcp_server import McpRouter


ROOT = Path(__file__).resolve().parents[2]
SCENARIO = ROOT / "deploy/scenarios/automotive_shift.json"


class AutomotiveDesktopTests(TestCase):
    def setUp(self):
        scene = json.loads(SCENARIO.read_text(encoding="utf-8"))
        self.scene = scene
        state_dir = Path(self.enterContext(TemporaryDirectory(dir=ROOT / ".tmp")))
        example = load_config(ROOT / "iuos.toml.example")
        pure_planning = {key: value for key, value in example.raw_config.items() if key not in ("fuxa", "openplc")}
        config = replace(example, state_dir=state_dir, raw_config=pure_planning,
                         plant_namespace=scene["plant_namespace"], planning_model="automotive-sequence")
        aps = {key: scene[key] for key in ("lines", "setup")}
        erp = {key: value for key, value in scene.items() if key not in aps}
        self.erp = self.enterContext(patch("iuos.adapters.shift_snapshot.read_shift_erp", return_value=erp))
        self.aps = self.enterContext(patch("iuos.adapters.shift_snapshot.read_shift_frepple", return_value=aps))
        self.ports = build_fake_bundle()
        self.ports.execution.tracks_window = True
        self.runtime = build_runtime(config, adapters=self.ports)
        self.addCleanup(self.runtime.close)
        self.mcp = McpRouter(self.runtime)

    def call(self, name, **arguments):
        return self.mcp._request("tools/call", {"name": name, "arguments": arguments})

    def test_snapshot_reads_native_orders_and_lines_in_both_entry_points(self):
        cockpit = _state(self.runtime)
        self.assertTrue(_health(self.runtime)["ok"])
        self.assertEqual(set(cockpit["resources"]), {"W1", "W2", "P", "A"})
        self.assertEqual(sum(row["quantity"] for row in cockpit["orders"].values()), 18)
        for order, row in cockpit["orders"].items():
            models = sorted({unit["model"] for unit in self.scene["vehicles"] if unit["order"] == order})
            self.assertEqual(row["item_id"], " / ".join(models) + (f"（{len(models)} 款）" if len(models) > 1 else ""))
        self.assertEqual(cockpit["planning"]["opening_buffers"], {"WP": 2, "PA": 2})
        self.assertEqual(cockpit["telemetry"], ())
        result = self.call("iuos_snapshot", order_ids=["SO-01"], domains=["erp"])["structuredContent"]
        self.assertEqual(set(result["orders"]), {"SO-01"})
        self.assertNotIn("resources", result)
        self.assertGreaterEqual(self.erp.call_count, 2)

    def test_catalog_names_enabled_ports_and_mcp_descriptions_are_industry_neutral(self):
        self.runtime.adapters = replace(self.ports, telemetry=None, control=None, process=None)
        catalog = catalog_payload(self.runtime)
        self.assertEqual({item["code"]: item["name"] for item in catalog["adapters"]},
                         {"ERP": "生产订单", "APS": "高级排程", "MES": "生产执行"})
        titles = {tool["name"]: tool["title"] for tool in catalog["tools"]}
        self.assertEqual(titles["iuos_verify_plan"], "排程与安全形式化校验")
        text = json.dumps(self.mcp._request("tools/list", {})["tools"], ensure_ascii=False)
        for term in ("车辆", "汽车", "焊装", "涂装", "总装"):
            self.assertNotIn(term, text)

    def test_missing_native_rules_stop_planning_with_diagnostic(self):
        from iuos.adapters.shift_erp import RULES

        self.erp.side_effect = ValueError(f"Expected one ERPNext {RULES} document, found 0")
        result = self.call("iuos_plan_schedule")
        self.assertTrue(result["isError"])
        self.assertIn(RULES, result["content"][0]["text"])
        health = _health(self.runtime)
        self.assertFalse(health["ok"])
        self.assertFalse(health["adapters"]["order"].ready)
        self.assertIn(RULES, health["adapters"]["order"].detail)
        self.assertTrue(health["adapters"]["schedule"].ready)

    def test_invalid_frepple_setup_only_marks_schedule_unready(self):
        del self.aps.return_value["setup"]["P"]
        health = _health(self.runtime)
        self.assertFalse(health["ok"])
        self.assertTrue(health["adapters"]["order"].ready)
        self.assertFalse(health["adapters"]["schedule"].ready)
        self.assertIn("setup", health["adapters"]["schedule"].detail)

    def test_health_reports_both_failures_and_rechecks_after_recovery(self):
        self.erp.side_effect = ConnectionError("internal transport details")
        self.aps.side_effect = ValueError("invalid cycle duration")
        health = _health(self.runtime)
        self.assertFalse(health["ok"])
        order, schedule = health["adapters"]["order"], health["adapters"]["schedule"]
        self.assertFalse(order.ready)
        self.assertFalse(schedule.ready)
        self.assertIn("ERPNext", order.detail)
        self.assertNotIn("internal transport details", order.detail)
        self.assertIn("invalid cycle duration", schedule.detail)
        self.erp.side_effect = self.aps.side_effect = None
        self.assertTrue(_health(self.runtime)["ok"])

    def test_material_updates_are_visible_to_snapshot_diagnosis_and_plan(self):
        first = self.call("iuos_snapshot", domains=["erp"])["structuredContent"]["planning"]
        self.assertEqual(first["materials"]["supplies"][-1]["available_at"], "08:10:00")
        self.assertEqual(first["material_shortages"], [])
        delayed = deepcopy(self.scene)
        delayed["materials"]["supplies"][-1].update(available_at="08:51:00", available_s=3060)
        self.erp.return_value["materials"] = delayed["materials"]
        diagnostics = self.call("iuos_diagnose")["structuredContent"]
        shortage = diagnostics["material_shortages"][0]
        self.assertEqual(shortage["orders"], ["SO-01", "SO-02"])
        self.assertEqual(shortage["next_supply"]["source_doc"], "ASN-PACK-01")
        result = self.call("iuos_plan_schedule")["structuredContent"]
        self.assertEqual(result["status"], "INFEASIBLE")
        self.assertTrue(result["infeasibility_explanation"]["sufficient_conflict_set"])
        self.assertEqual(result["material_shortages"][0], shortage)

    def test_verification_rejects_candidate_after_a_receipt_edit(self):
        plan = self.call("iuos_plan_schedule")["structuredContent"]
        delayed = deepcopy(self.scene)
        delayed["materials"]["supplies"][-1].update(available_at="08:41:00", available_s=2460)
        self.erp.return_value["materials"] = delayed["materials"]
        result = self.call("iuos_verify_plan", plan_id=plan["plan_id"])["structuredContent"]
        self.assertFalse(result["ok"])
        self.assertEqual(result["violations"][0]["invariant"], "source_revision")
        self.assertIn("源数据已变化", result["violations"][0]["reason"])

    def test_dispatch_requires_known_plan_and_profile_rejects_plc_codegen(self):
        result = self.call("iuos_stage_dispatch", plan_id="p", cert_id="c")
        self.assertTrue(result["isError"])
        self.assertIn("not found", result["content"][0]["text"])
        plc = self.call("iuos_verify_plan", plan_id="p", include_plc_codegen=True)
        self.assertIn("PLC", plc["content"][0]["text"])
        result = self.call("iuos_plan_schedule", order_ids=["SO-01"])
        self.assertTrue(result["isError"])
        self.assertIn("整班", result["content"][0]["text"])
        self.assertEqual(len(self.mcp._request("tools/list", {})["tools"]), 8)

    def stage_shift(self):
        plan = self.call("iuos_plan_schedule")["structuredContent"]
        proof = self.call("iuos_verify_plan", plan_id=plan["plan_id"])["structuredContent"]
        self.assertEqual((proof["verified"], proof["smt_status"]), (True, "UNSAT"))
        return self.call("iuos_stage_dispatch", plan_id=plan["plan_id"], cert_id=proof["cert_id"])["structuredContent"]

    def decide(self, ticket):
        return self.runtime.coordinator.decide(ticket["approval_id"], True, "operator")

    def delay_receipt(self):
        changed = deepcopy(self.erp.return_value["materials"])
        changed["supplies"][-1].update(available_at="08:41:00", available_s=2460)
        self.erp.return_value["materials"] = changed

    def test_approved_dispatch_and_replan_update_same_records(self):
        staged = self.stage_shift()
        state = _state(self.runtime)
        self.assertFalse(state["schedules"])
        self.assertEqual(len(state["planning"]["candidate_plan"]["schedules"]), 48)
        self.assertEqual(self.decide(staged).status, "committed")
        actions = [entry.action for entry in self.runtime.ring0.list_audit()]
        for action in ("approval.staged", "approval.dispatching", "approval.committed"):
            self.assertIn(action, actions)
        self.assertTrue(self.runtime.ring0.verify_audit_chain())
        original = self.call("iuos_snapshot")["structuredContent"]
        self.assertEqual((len(original["schedules"]), len(original["executions"])), (48, 48))
        self.delay_receipt()
        self.assertEqual(len(self.call("iuos_diagnose")["structuredContent"]["process_version_drift"]), 48)
        replacement = self.stage_shift()
        expected = next(row for row in replacement["operations"] if row["operation_id"] == "A/V11")
        self.assertEqual(self.decide(replacement).status, "committed")
        updated = self.call("iuos_snapshot")["structuredContent"]
        for group in ("schedules", "executions"):
            self.assertEqual(original[group].keys(), updated[group].keys())
            row = next(row for row in updated[group].values() if row["operation_id"] == "A/V11")
            self.assertEqual(row["starts_at"], expected["starts_at"])
        self.assertFalse(self.call("iuos_diagnose")["structuredContent"]["process_version_drift"])

    def test_changed_material_while_awaiting_approval_aborts_before_writes(self):
        staged = self.stage_shift()
        self.delay_receipt()
        self.assertEqual(self.decide(staged).status, "rolled_back")
        self.assertFalse(self.ports.schedule.records or self.ports.execution.records)
        self.assertNotIn("schedule.write", self.ports.schedule.events)

    def test_another_order_booking_the_same_line_invalidates_approval(self):
        from iuos.domain import ScheduleAllocation

        staged = self.stage_shift()
        op = staged["operations"][0]
        reservation = ScheduleAllocation("existing", "OTHER", "operation", op["resource_ids"],
                                         op["starts_at"], op["ends_at"], quantity=1)
        self.ports.schedule.records[reservation.allocation_id] = reservation
        self.assertEqual(self.decide(staged).status, "rolled_back")
        self.assertEqual(self.ports.schedule.records, {"existing": reservation})
        self.assertFalse(self.ports.execution.records)

    def test_dispatch_row_change_after_staging_aborts(self):
        staged = self.stage_shift()
        self.ports.schedule.versions["SO-01"] = 1
        self.assertEqual(self.decide(staged).status, "rolled_back")
        self.assertNotIn("schedule.write", self.ports.schedule.events)

    def test_operator_can_reconcile_after_failed_compensation(self):
        staged = self.stage_shift()
        self.ports.execution.fail_write = self.ports.schedule.fail_compensation = True
        failed = self.decide(staged)
        self.assertEqual(failed.status, "recovery_required")
        aps = self.ports.schedule
        self.assertEqual(len(aps.records), 48)
        # This port exposes the same reviewed-rollback contract as the native APS adapter.
        def preview(receipt):
            return {key: {"current": aps.records[key].operation_id, "restore": value,
                          "revision": aps.read_versions([aps.records[key].order_id])[aps.records[key].order_id]}
                    for key, value in receipt.compensation.items()}

        compensate = aps.compensate
        def reviewed_compensation(receipt, *, reviewed):
            self.assertEqual(dict(reviewed), preview(receipt))
            return compensate(receipt)

        with (patch.object(aps, "recovery_preview", preview, create=True),
              patch.object(aps, "compensate", reviewed_compensation)):
            aps.fail_compensation = False
            ticket = self.call("iuos_stage_recovery", tx_id=failed.tx_id, reconcile_records=True)["structuredContent"]
            self.assertEqual(len(ticket["record_reconciliation"]["schedule"]), 48)
            self.assertEqual(self.decide(ticket).status, "rolled_back")
        self.assertFalse(aps.records or self.ports.execution.records)

    def test_failed_mes_write_compensates_aps(self):
        staged = self.stage_shift()
        self.ports.execution.fail_write = True
        self.assertEqual(self.decide(staged).status, "rolled_back")
        self.assertIn("schedule.compensate", self.ports.schedule.events)
        self.assertFalse(self.ports.schedule.records or self.ports.execution.records)
