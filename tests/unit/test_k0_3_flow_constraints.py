"""Flow CP-SAT and certificate regressions for stage qualifications, lag and live measurements."""

from dataclasses import replace
from datetime import datetime, timedelta
from json import loads
from pathlib import Path
from unittest import TestCase

from iuos.adapters.southbound_fidelity import FidelityError, verify_input_fidelity
from iuos.adapters.shift_graph import shift_graph
from iuos.domain import OperationalState, TelemetrySample
from iuos.engine import CoverageError, plan_schedule, verify_plan
from iuos.engine._flow_rules import verify_flow_rules
from tests.fakes.k0_snapshots import schedulable_view, translate
from tests.fakes.industrial import build_fake_bundle


def view():
    raw = schedulable_view("flow_sequence")
    zone = raw["buffers"][0]
    zone["capacity"] = zone["lanes"][0]["capacity"] = 1
    zone["min_lag_s"] = 7
    return raw


class FlowStageConstraints(TestCase):
    def test_native_shift_catalog_preserves_stages_and_line_specific_cycles(self):
        path = Path(__file__).resolve().parents[2] / "deploy/scenarios/automotive_shift.json"
        graph = shift_graph(loads(path.read_text(encoding="utf-8")), build_fake_bundle())
        process, = graph.processes.values()
        flow = graph.planning.flow
        self.assertEqual([op.operation_id for op in process.operations], list(flow.stages))
        for i, op in enumerate(process.operations):
            cycles = {rid: line.cycle_s for rid, line in flow.lines.items() if line.stage == op.operation_id}
            self.assertEqual(op.parameters["resource_cycle_s"], cycles)
            self.assertEqual(op.predecessor_ids, flow.stages[max(0, i-1):i])

    def test_unbound_competing_definitions_fail_closed_before_solving_or_certifying(self):
        graph = translate(view())
        plan = plan_schedule(graph)
        process, = graph.processes.values()
        original = process.operations[0]
        variants = tuple(replace(original, operation_instance_id=k, required_capabilities={k})
                         for k in ("blue-only", "red-only"))
        ambiguous = replace(process, operations=(*variants, *process.operations[1:]))
        graph = replace(graph, processes={process.process_id: ambiguous})
        with self.assertRaises(CoverageError) as error:
            plan_schedule(graph)
        self.assertIn("ambiguous_operation_instance", error.exception.unsupported)
        self.assertFalse(verify_plan(plan, graph).verified)
    def test_deleted_solver_qualification_projection_is_a_fidelity_error(self):
        raw = view()
        graph = translate(raw)
        flow = graph.planning.flow
        units = tuple(replace(u, operation_constraints=()) for u in flow.units)
        forged = replace(graph, planning=replace(graph.planning, flow=replace(flow, units=units)))
        with self.assertRaises(FidelityError) as error:
            verify_input_fidelity(raw, forged)
        self.assertIn("operation_constraints", str(error.exception.missing_constraints))

    def test_native_operation_requirements_apply_without_a_wire_projection(self):
        graph = translate(view())
        early = plan_schedule(graph)
        flow = graph.planning.flow
        flow = replace(flow, units=tuple(replace(u, operation_constraints=()) for u in flow.units))
        process, = graph.processes.values()
        first, last = sorted(process.operations, key=lambda op: len(op.predecessor_ids))
        newer = replace(process, operations=(first, replace(last, min_lag_s=120)))
        native = replace(graph, processes={process.process_id: newer}, planning=replace(graph.planning, flow=flow),
                         snapshot_id=None, consistency=None, source_constraints_digest="", normalized_constraints_digest="")
        candidate = plan_schedule(native)
        self.assertTrue(verify_plan(candidate, native).verified)
        self.assertEqual(candidate.makespan_s, first.duration_s + 120 + last.duration_s)
        cert = verify_plan(replace(early, snapshot_id=None, consistency=None, source_constraints_digest="",
                                   normalized_constraints_digest=""), native)
        self.assertFalse(cert.verified)
        self.assertIn("precedence", str(cert.violations))

    def test_operation_lag_keeps_physical_buffer_arrival_and_refutes_an_early_start(self):
        raw = view()
        earlier = plan_schedule(translate(raw))
        raw["processes"]["operations"][-1]["min_lag_s"] = 75
        graph = translate(raw)
        plan = plan_schedule(graph)
        self.assertTrue(plan.feasible)
        self.assertTrue(verify_plan(plan, graph).verified)
        times = {op.resource_ids[0]: op for op in plan.operations}
        self.assertEqual(times["machine-finish"].start_s - times["machine-form"].end_s, 75)
        report = verify_flow_rules(graph.planning.flow, plan.flow_result)
        arrival = next(e["time_s"] for e in report["buffers"]["queue"]["events"] if e["arrivals"])
        self.assertEqual(arrival, times["machine-form"].end_s + 7)
        forged = replace(earlier, source_constraints_digest=graph.source_constraints_digest,
                         normalized_constraints_digest=graph.normalized_constraints_digest)
        cert = verify_plan(forged, graph)
        self.assertFalse(cert.verified)
        self.assertIn("precedence", str(cert.violations))

    def test_all_stages_require_declared_roles_and_capabilities(self):
        for stage in (0, 1):
            for field, wanted in (("required_roles", "specialist"), ("required_capabilities", "calibrated")):
                with self.subTest(stage=stage, requirement=field):
                    raw = view()
                    baseline = plan_schedule(translate(raw))
                    raw["processes"]["operations"][stage][field] = [wanted]
                    graph = translate(raw)
                    self.assertEqual(plan_schedule(graph).status, "INFEASIBLE")
                    forged = replace(baseline, source_constraints_digest=graph.source_constraints_digest,
                                     normalized_constraints_digest=graph.normalized_constraints_digest)
                    cert = verify_plan(forged, graph)
                    self.assertFalse(cert.verified)
                    self.assertIn("resource_qualified", str(cert.violations))
                    resource = raw["resources"][stage]
                    resource.setdefault("groups" if field == "required_roles" else "capabilities", []).append(wanted)
                    qualified = translate(raw)
                    self.assertTrue(verify_plan(plan_schedule(qualified), qualified).verified)

    def test_graph_telemetry_refutes_forged_flow_on_each_assigned_stage(self):
        graph = translate(view())
        plan = plan_schedule(graph)
        for rid in graph.resources:
            for metrics in ({"stale": True}, {"spindle_temp_c": 65}):
                with self.subTest(line=rid, measurement=metrics):
                    sample = TelemetrySample(rid, graph.synced_at, OperationalState.IDLE, metrics)
                    measured = replace(graph, telemetry=(sample,))
                    cert = verify_plan(plan, measured, max_spindle_temp_c=60)
                    self.assertFalse(cert.verified)
                    self.assertIn("resource_available", str(cert.violations))
                    self.assertIn(rid, str(cert.violations))

    def test_unflagged_sample_expires_at_the_frozen_cut_with_configured_poll_horizon(self):
        graph = translate(view())
        plan = plan_schedule(graph)
        rid = next(iter(graph.resources))
        cut = datetime.fromisoformat(graph.synced_at)
        for age, window, accepted in ((10, None, True), (11, None, False), (59, 60, True),
                                      (61, 60, False), (-121, 60, False)):
            with self.subTest(age=age, horizon=window):
                measurements = {"poll_stale_seconds": window} if window is not None else {}
                sample = TelemetrySample(rid, (cut - timedelta(seconds=age)).isoformat(), OperationalState.IDLE, measurements)
                cert = verify_plan(plan, replace(graph, telemetry=(sample,)))
                self.assertEqual(cert.verified, accepted, cert.violations)
                if not accepted:
                    self.assertIn("stale telemetry", str(cert.violations))

    def test_predecessor_lag_and_successor_maximum_wait(self):
        raw = view()
        raw["buffers"][0]["min_lag_s"] = 75
        candidate = plan_schedule(translate(raw))
        a, b = raw["processes"]["operations"]
        a["min_lag_s"], b["parameters"]["max_wait_s"] = 75, 1
        graph = translate(raw)
        process, = graph.processes.values()
        self.assertEqual(len(process.operations), 2)
        failed = plan_schedule(graph)
        self.assertEqual(failed.status, "INFEASIBLE")
        self.assertIn("max_wait_s", str(failed.infeasibility_explanation["conflict_set"]))
        candidate = replace(candidate, source_constraints_digest=graph.source_constraints_digest,
                            normalized_constraints_digest=graph.normalized_constraints_digest)
        certificate = verify_plan(candidate, graph)
        self.assertFalse(certificate.verified)
        self.assertIn("max_wait", {v["invariant"] for v in certificate.violations})
