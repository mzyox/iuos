"""Maximum waits bind each flow unit to its own upstream completion."""
from dataclasses import replace
from unittest import TestCase

from iuos.adapters.southbound_fidelity import FidelityError, verify_input_fidelity
from iuos.domain.flow_requirements import shift_operations
from iuos.engine import CoverageError, plan_schedule, verify_plan
from iuos.engine._flow_rules import verify_flow_rules
from iuos.engine.solver import solve_flow_schedule
from southbound_bridge.layout import flow_layout
from tests.fakes.coverage_cases import FLOW, checked_graph, cut, parallel, stamp
from tests.fakes.coverage_mutations import project, retime, schedule_rows
from tests.fakes.k0_snapshots import translate
from tests.unit.test_k0_3_opening_lag import frozen_cell


def bounded(cutoff, lower=0, *, buffer=0):
    view = cut(FLOW, 1)
    pred, succ = view["processes"]["operations"]
    pred["min_lag_s"] = lower
    succ["parameters"]["max_wait_s"] = cutoff
    view["buffers"][0]["min_lag_s"] = buffer
    return view


class FlowWaitTests(TestCase):
    def test_conflict_has_both_actual_assumptions_for_each_lower_bound(self):
        for source in ("process", "buffer"):
            view = bounded(1, 75 if source == "process" else 0, buffer=75 if source == "buffer" else 0)
            plan = plan_schedule(translate(view))
            self.assertEqual(plan.status, "INFEASIBLE")
            core = plan.infeasibility_explanation["conflict_set"]
            self.assertEqual({row["constraint"] for row in core}, {"min_lag", "max_wait_s"})
            maximum = next(row for row in core if row["constraint"] == "max_wait_s")
            self.assertEqual((maximum["min_lag_s"], maximum["max_wait_s"]), (75, 1))

    def test_tight_window_and_stale_forgery(self):
        graph = translate(bounded(75, 75))
        plan = plan_schedule(graph)
        self.assertTrue(verify_plan(plan, graph).verified)
        raw, rows = schedule_rows(graph, plan)
        pred, succ = sorted(rows, key=lambda r: r["wire"]["start_s"])
        self.assertEqual(succ["wire"]["start_s"] - pred["wire"]["end_s"], 75)
        retime(succ, pred["wire"]["end_s"] + 76)
        forged = project(graph, plan, raw, rows)
        cert = verify_plan(forged, graph)
        self.assertFalse(cert.verified)
        self.assertIn("max_wait", {failure["invariant"] for failure in cert.counterexample["violations"]})
        report = verify_flow_rules(graph.planning.flow, forged.flow_result)
        self.assertTrue(any("max_wait" in msg for msg in report["violations"]))

    def test_opening_requires_frozen_evidence_and_checks_elapsed_wait(self):
        for prior, limit, expected in ((-140, 139, "INFEASIBLE"), (-140, 140, "OPTIMAL")):
            view = frozen_cell(-125, completed_s=prior)
            view["processes"]["operations"][-1]["parameters"]["max_wait_s"] = limit
            graph = translate(view)
            plan = plan_schedule(graph, objective="makespan")
            self.assertEqual(plan.status, expected)
            if plan.feasible:
                self.assertTrue(verify_plan(plan, graph).verified)
        view = frozen_cell(-125)
        view["processes"]["operations"][-1]["parameters"]["max_wait_s"] = 240
        with self.assertRaises(CoverageError) as rejected:
            plan_schedule(translate(view))
        self.assertIn("max_wait_s", rejected.exception.unsupported)

    def test_machine_window_pushes_predecessor_later_to_preserve_zero_wait(self):
        view = bounded(0)
        line = next(row for row in view["resources"] if row["role"] == "finish")
        line["unavailable_windows"] = [[stamp(view, 0), stamp(view, 300)]]
        graph = translate(view)
        plan = plan_schedule(graph, objective="makespan")
        self.assertTrue(verify_plan(plan, graph).verified)
        pred, succ = sorted(plan.operations, key=lambda op: op.start_s)
        self.assertEqual((pred.end_s, succ.start_s), (300, 300))

    def test_two_simultaneous_completions_pinpoint_competing_visits_and_finishing_station(self):
        view = cut(FLOW, 2)
        parallel(view)
        view["processes"]["operations"][1]["parameters"]["max_wait_s"] = 0
        for unit, rid in zip(view["units"], ("machine-form", "parallel-form"), strict=True):
            view["executions"].append(dict(execution_id="done-" + unit["unit_id"], unit_id=unit["unit_id"],
                order_id=unit["order_id"], operation_id="form", resource_id=rid, completed_quantity=1,
                state="completed", actual_starts_at=stamp(view, 0), actual_ends_at=stamp(view, 60)))
        plan = plan_schedule(checked_graph(view), as_of=stamp(view, 60))
        self.assertEqual(plan.status, "INFEASIBLE")
        core = plan.infeasibility_explanation["conflict_set"]
        self.assertIn(("resource_non_overlap", "machine-finish"), [(r["constraint"], r["object_id"]) for r in core])
        self.assertCountEqual([r["unit_id"] for r in core if r["constraint"] == "max_wait_s"],
                              [u["unit_id"] for u in view["units"]])

    def test_large_nonbinding_integer_and_loss_of_wire_projection(self):
        view = bounded(2 ** 80)
        graph = translate(view)
        plan = plan_schedule(graph)
        self.assertTrue(verify_plan(plan, graph).verified)
        flow = graph.planning.flow
        unit, = flow.units
        stripped = [dict(rule) for rule in unit.operation_constraints]
        del stripped[1]["max_wait_s"]
        altered = replace(flow, units=(replace(unit, operation_constraints=stripped),))
        with self.assertRaises(FidelityError):
            verify_input_fidelity(view, replace(graph, planning=replace(graph.planning, flow=altered)))

    def test_native_per_unit_constraints_survive_bridge_round_trip(self):
        view = cut(FLOW, 2)
        graph = checked_graph(view)
        flow = graph.planning.flow
        units = []
        for i, unit in enumerate(flow.units):
            rules = [dict(r) for r in unit.operation_constraints]
            rules[1]["max_wait_s"] = i + 1
            units.append(replace(unit, operation_constraints=rules))
        flow = replace(flow, units=units)
        process, = graph.processes.values()
        process = replace(process, operations=shift_operations(flow))
        native = replace(graph, planning=replace(graph.planning, flow=flow), processes={process.process_id: process})
        _, _, wire_units, wire_processes, _ = flow_layout(native)
        for row, wire in zip(view["units"], wire_units, strict=True):
            row["route"] = wire["route"]
        view["processes"] = wire_processes
        rebuilt = checked_graph(view)
        self.assertEqual([u.operation_constraints[1]["max_wait_s"] for u in rebuilt.planning.flow.units], [1, 2])

    def test_native_truncated_route_needs_an_anchor_for_the_catalog_wait(self):
        graph = translate(bounded(50))
        flow = graph.planning.flow
        unit, = flow.units
        truncated = replace(unit, route=("finish",), operation_constraints=())
        flow = replace(flow, units=(truncated,), inter_stage_buffers={})
        graph = replace(graph, planning=replace(graph.planning, flow=flow))
        with self.assertRaises(CoverageError) as error:
            plan_schedule(graph)
        self.assertIn("max_wait_s", error.exception.unsupported)

    def test_standalone_flow_interfaces_refuse_a_bounded_transfer_without_a_modeled_link(self):
        graph = translate(bounded(10))
        plan = plan_schedule(graph)
        broken = replace(graph.planning.flow, inter_stage_buffers={})
        with self.assertRaises(CoverageError) as error:
            solve_flow_schedule(broken)
        self.assertIn("max_wait_s", error.exception.unsupported)
        report = verify_flow_rules(broken, plan.flow_result)
        self.assertFalse(report["ok"])
        self.assertTrue(any("max_wait" in message for message in report["violations"]))

    def test_opening_completion_carries_its_outgoing_lower_bound_to_raw_verification(self):
        view = frozen_cell(-130, completed_s=-150)
        pred, succ = view["processes"]["operations"]
        pred["min_lag_s"] = 240
        succ["parameters"]["max_wait_s"] = 250
        graph = translate(view)
        plan = plan_schedule(graph, objective="makespan")
        self.assertTrue(verify_plan(plan, graph).verified)
        raw, rows = schedule_rows(graph, plan)
        opener = next(row for row in rows if row["owner"] == "opening")
        self.assertEqual(opener["wire"]["start_s"], 90)
        retime(opener, 89)
        forged = project(graph, plan, raw, rows)
        raw_report = verify_flow_rules(graph.planning.flow, forged.flow_result, executions=graph.executions.values())
        self.assertTrue(any("max_wait" in msg for msg in raw_report["violations"]))
