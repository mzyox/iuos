"""Configured native OT ports share plant resource IDs with planning and MES."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from iuos.adapters import FuxaScadaAdapter, OpenPlcAdapter, build_native_adapters
from iuos.adapters.planning import planning_source
from iuos.domain import ExecutionRecord, OperationalState, TelemetrySample
from iuos.engine import plan_schedule, sync_semantic_graph, verify_plan
from iuos.engine.st_codegen import prove_st_interlocks, split_plc_programs
from tests.fakes.industrial import build_fake_bundle
from tests.unit.test_adapters import MemoryHttp, ORIGIN


class NativeOTHealth(TestCase):
    def rolling(self, state, fault_state, metrics):
        origin = datetime(2026, 11, 10, 8, tzinfo=UTC)
        cutoff = origin + timedelta(minutes=10)
        start, end = origin.isoformat(), cutoff.isoformat()
        done = state == "completed"
        card = ExecutionRecord("job", "ORD-A", "cut", state, int(done), "M1", "as-built",
                               start, end, actual_starts_at=start, actual_ends_at=end if done else "")
        ports = build_fake_bundle(executions=[card])
        ports.telemetry.samples["M1"] = replace(ports.telemetry.samples["M1"], state=fault_state, measurements=metrics)
        graph = sync_semantic_graph("plant", ports, shift_started_at=start)
        plan = plan_schedule(graph, ["ORD-A"], as_of=end)
        self.assertTrue(plan.feasible)
        self.assertTrue(verify_plan(plan, graph).verified)
        self.assertEqual(graph.executions["job"], card)
        return verify_plan(plan, graph, include_plc_codegen=True)

    def test_completed_hot_machine_has_an_unconditionally_stopped_program(self):
        cert = self.rolling("completed", OperationalState.RUNNING, {"spindle_temp_c": 98})
        self.assertTrue(cert.verified, cert.counterexample)
        self.assertIn("M1", cert.standby_resources)
        blocks = dict(split_plc_programs(cert.structured_text, ("M1", "M3")))
        self.assertTrue(prove_st_interlocks(blocks["M1"], require_stopped=True)[0])

    def test_running_mes_actual_on_faulted_resource_blocks_control_certificate(self):
        for state, metrics in ((OperationalState.STOPPED, {}), (OperationalState.RUNNING, {"spindle_temp_c": 90}),
                               (OperationalState.IDLE, {"stale": True})):
            with self.subTest(state=state, metrics=metrics):
                cert = self.rolling("running", state, metrics)
                self.assertFalse(cert.verified)
                self.assertEqual(cert.counterexample["resource_id"], "M1")
                self.assertFalse(cert.structured_text)

    def test_inventory_configuration_connects_each_declared_port(self):
        config = dict(runtime={"plant_namespace": "cell"}, inventory={"source_warehouses": ["raw"], "wip_warehouse": "wip"},
                      resource_aliases={"cell:M": "M"}, erpnext={"base_url": ORIGIN}, frepple={"base_url": ORIGIN})
        plc = dict(base_url=ORIGIN, modbus_host="localhost", resource_ids=["cell:M"])
        project = {"devices": {"p": {"tags": {key: {"name": "cell:M " + key} for key in ("State", "Temp", "Alarm")}}}}
        rows = [{"id": key, "value": value, "ts": datetime.now(UTC).isoformat()} for key, value in
                (("State", 2), ("Temp", 805), ("Alarm", "overload"))]
        http = MemoryHttp({("GET", "/api/project"): project, ("GET", "/api/getTagValue"): rows})
        for scada, control in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(scada=scada, control=control):
                options = dict(config)
                if scada:
                    options["fuxa"] = {"base_url": ORIGIN}
                if control:
                    options["openplc"] = plc
                ports = build_native_adapters(options, transport=http)
                self.assertEqual(isinstance(ports.control, OpenPlcAdapter), control)
                self.assertEqual(isinstance(ports.telemetry, FuxaScadaAdapter), scada)
                self.assertIsNotNone(ports.inventory)
                if scada:
                    sample, = ports.telemetry.read_telemetry(["M"])
                    self.assertEqual((sample.resource_id, sample.state), ("M", OperationalState.STOPPED))
                    self.assertEqual(sample.measurements, {"spindle_temp_c": 80.5, "alarm_code": "overload"})
                if control:
                    self.assertEqual(ports.control.controller_groups(["M"]), (("M",),))

    def test_shift_source_reads_configured_health_and_preserves_mes_progress(self):
        root = Path(__file__).resolve().parents[2]
        scene = json.loads((root / "deploy/scenarios/automotive_shift.json").read_text(encoding="utf-8"))
        scene["vehicles"] = [scene["vehicles"][0]]
        scene["orders"] = [{**scene["orders"][0], "quantity": 1}]
        plant = scene["plant_namespace"]
        values = [TelemetrySample(rid, datetime.now(UTC).isoformat(), OperationalState.IDLE,
                                  {"spindle_temp_c": 30}) for rid in scene["lines"]]
        ports = build_fake_bundle(telemetry=values)
        raw = dict(runtime={"max_spindle_temp_c": 40}, erpnext={"base_url": ORIGIN}, frepple={"base_url": ORIGIN})
        configured = {**raw, "fuxa": {"base_url": ORIGIN}}
        source = planning_source("flow_sequence", configured, {}, plant, ports, default=lambda: None)
        self.enterContext(patch.object(source, "read", return_value=scene))
        healthy = source.sync_graph()
        self.assertEqual(len(healthy.telemetry), len(values))
        candidate = plan_schedule(healthy, max_solve_seconds=2)
        self.assertTrue(candidate.feasible)
        line = candidate.operations[-1].resource_ids[0]
        ports.telemetry.samples[line] = replace(ports.telemetry.samples[line], measurements={"spindle_temp_c": 41})
        graph = source.sync_graph()
        self.assertEqual(graph.executions, healthy.executions)
        self.assertEqual(graph.resources[line].state, OperationalState.STOPPED)
        self.assertFalse(verify_plan(candidate, graph).verified)
        self.assertFalse(plan_schedule(graph, max_solve_seconds=2).feasible)
        ports.telemetry.samples[line] = replace(ports.telemetry.samples[line], measurements={"stale": True})
        stale = source.sync_graph()
        self.assertEqual(stale.resources[line].state, OperationalState.DEGRADED)
        self.assertFalse(verify_plan(candidate, stale).verified)
        del ports.telemetry.samples[line]
        missing = source.sync_graph()
        self.assertEqual(missing.resources[line].state, OperationalState.DEGRADED)
        self.assertFalse(plan_schedule(missing, max_solve_seconds=2).feasible)
        self.assertIsNone(planning_source("flow_sequence", raw, {}, plant, ports, default=lambda: None).adapters.telemetry)
        native = planning_source("flow_sequence", configured, {}, plant, None, default=lambda: None)
        self.assertIsInstance(native.adapters.telemetry, FuxaScadaAdapter)
