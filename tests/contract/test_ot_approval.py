"""Observe physical availability through public read, approval and planning transports."""

from dataclasses import replace
from datetime import datetime, timedelta
import json
from unittest import TestCase

from iuos.domain import OperationalState, ScheduleAllocation
from iuos.engine.st_codegen import prove_st_interlocks, split_plc_programs
from tests.contract import test_mcp_and_api as api


class OTApproval(TestCase):
    def setUp(self):
        driver = self.driver = api.McpAndApiTests()
        self.addCleanup(driver.doCleanups)
        driver.setUp()
        driver._initialize(api._VERSIONS[-1])
        ports = self.ports = driver.adapters
        self.project = tuple(sorted(ports.control.snapshots))
        for rid, snapshot in ports.control.snapshots.items():
            ports.control.snapshots[rid] = replace(snapshot, project_resources=self.project)
        spare = ports.schedule.resources["M2"]
        ports.schedule.resources["M2"] = replace(spare, capabilities={"precision"}, metrics={"power_kw": 40})
        origin = self.driver.runtime.sync_snapshot().planning.shift_started_at
        end = (datetime.fromisoformat(origin) + timedelta(minutes=20)).isoformat()
        ports.schedule.records["old"] = ScheduleAllocation("old", "ORD-A", "cut", ("M1",), origin, end)

    def test_fault_after_staging_blocks_decision_then_routes_to_standby_capable_machine(self):
        driver, ports = self.driver, self.ports
        args = dict(work_order_ids=["ORD-A"], objective="makespan_energy")
        original = ports.telemetry.samples["M1"]
        for name, state, metrics in (("overheated", OperationalState.RUNNING, {"spindle_temp_c": 91}),
                                     ("stale", OperationalState.IDLE, {"stale": True}),
                                     ("stopped", OperationalState.STOPPED, {"alarm_code": "A01"})):
            with self.subTest(fault=name):
                ports.telemetry.samples["M1"] = original
                plan = driver._tool("iuos_plan_schedule", **args)
                self.assertEqual(plan["operations"][0]["resource_ids"], ["M1"])
                cert = driver._tool("iuos_verify_plan", plan_id=plan["plan_id"], include_plc_codegen=True)
                ticket = driver._tool("iuos_stage_dispatch", plan_id=plan["plan_id"], cert_id=cert["cert_id"])
                ports.telemetry.samples["M1"] = replace(original, state=state, measurements=metrics)
                faults = driver._tool("iuos_diagnose", work_order_ids=["ORD-A"])["allocation_faults"]
                status, _, raw = driver._request("GET", "/api/v1/state")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(raw)["diagnostics"]["allocation_faults"], faults)
                fault, = faults
                self.assertEqual((fault["resource_id"], fault["overheated"], fault["stale"]),
                                 ("M1", name == "overheated", name == "stale"))
                self.assertEqual(fault["alarm_code"], metrics.get("alarm_code"))
                decision = driver._decide(ticket["approval_id"], token=driver.runtime.approval_secret)
                self.assertEqual(decision["status"], "rolled_back")
                self.assertEqual(driver._mutations(), [])
                self.assertEqual(ports.execution.records, {})
                rerouted = driver._tool("iuos_plan_schedule", **args)
                self.assertEqual(rerouted["operations"][0]["resource_ids"], ["M2"])
                proof = driver._tool("iuos_verify_plan", plan_id=rerouted["plan_id"], include_plc_codegen=True)
                self.assertTrue(proof["verified"], proof)
                self.assertEqual(proof["standby_resources"], ["M1"])
                programs = dict(split_plc_programs(proof["structured_text"], self.project))
                self.assertTrue(prove_st_interlocks(programs["M1"], require_stopped=True)[0])
