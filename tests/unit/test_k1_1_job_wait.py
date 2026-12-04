"""Physical transfer windows in a discrete operation DAG."""

from dataclasses import replace
from unittest import TestCase

from iuos.engine import plan_schedule, verify_plan
from tests.fakes.coverage_cases import JOB, checked_graph, cut, forked_dag, stamp


def transfer(lag, maximum, *, blocked_until=0):
    view = cut(JOB, 1)
    source, sink = view["processes"]["operations"]
    source["min_lag_s"] = lag
    sink["parameters"]["max_wait_s"] = maximum
    if blocked_until:
        resource = next(r for r in view["resources"] if r["role"] == "finish")
        resource["unavailable_windows"] = [[stamp(view, 0), stamp(view, blocked_until)]]
    return view


def solve(graph):
    return plan_schedule(graph, objective="makespan", approval_lead_seconds=0)


class JobWaitTests(TestCase):
    def test_window_above_solver_integer_range_is_nonbinding(self):
        graph = checked_graph(transfer(75, 2**80))
        plan = solve(graph)
        self.assertEqual(plan.status, "OPTIMAL")
        self.assertTrue(verify_plan(plan, graph).verified)

    def test_strictly_inconsistent_edge_reports_both_assumptions(self):
        graph = checked_graph(transfer(75, 1))
        plan = solve(graph)
        self.assertEqual(plan.status, "INFEASIBLE")
        explanation = plan.infeasibility_explanation
        core = explanation["conflict_set"]
        self.assertEqual(core, explanation["sufficient_conflict_set"])
        self.assertEqual(explanation["proof_level"], "sufficient")
        self.assertEqual({row["constraint"] for row in core}, {"max_wait_s", "min_lag"})
        upper, = (row for row in core if row["constraint"] == "max_wait_s")
        self.assertEqual((upper["min_lag_s"], upper["max_wait_s"]), (75, 1))
        self.assertTrue(any(row.get("minimum_required_max_wait_s") == 75 for row in plan.critical_thresholds))

    def test_tight_window_moves_upstream_work_and_refutes_one_second_excess(self):
        view = transfer(75, 75, blocked_until=200)
        graph = checked_graph(view)
        plan = solve(graph)
        self.assertEqual(plan.status, "OPTIMAL")
        self.assertTrue(verify_plan(plan, graph).verified)
        source, sink = sorted(plan.operations, key=lambda op: op.start_s)
        self.assertEqual((source.end_s, sink.start_s), (125, 200))
        moved = replace(sink, start_s=sink.start_s + 1, end_s=sink.end_s + 1,
                        starts_at=stamp(view, sink.start_s + 1), ends_at=stamp(view, sink.end_s + 1))
        cert = verify_plan(replace(plan, operations=(source, moved)), graph)
        self.assertIn("max_wait", {row["invariant"] for row in cert.violations})

    def test_each_predecessor_gets_its_own_zero_wait_constraint(self):
        view = transfer(0, 0)
        graph = forked_dag(view)
        plan = solve(graph)
        self.assertTrue(plan.feasible, plan.infeasibility_explanation)
        self.assertTrue(verify_plan(plan, graph).verified)
        incoming = {op.end_s for op in plan.operations if op.operation_id != "finish"}
        successor = next(op for op in plan.operations if op.operation_id == "finish")
        self.assertEqual(incoming, {successor.start_s})

    def test_completed_predecessor_cannot_be_pushed_past_a_calendar_squeeze(self):
        view = transfer(0, 20, blocked_until=200)
        view["executions"] = [dict(execution_id="finished", order_id=view["orders"][0]["order_id"], operation_id="form",
                                   resource_id="machine-form", state="completed", completed_quantity=1,
                                   actual_starts_at=stamp(view, 0), actual_ends_at=stamp(view, 60))]
        graph = checked_graph(view)
        plan = solve(graph)
        self.assertEqual(plan.status, "INFEASIBLE")
        reasons = plan.infeasibility_explanation["sufficient_conflict_set"]
        self.assertEqual({r["constraint"] for r in reasons}, {"max_wait_s", "unavailable_windows"})
        self.assertIn("machine-finish", {r["object_id"] for r in reasons})

    def test_buffer_transfer_without_explicit_dag_arc_still_has_a_wait_window(self):
        view = transfer(0, 5)
        view["processes"]["operations"][-1]["predecessor_ids"] = []
        view["buffers"][0]["min_lag_s"] = 20
        graph = checked_graph(view)
        plan = solve(graph)
        self.assertEqual(plan.status, "INFEASIBLE")
        view["processes"]["operations"][-1]["parameters"]["max_wait_s"] = 20
        adjacent = checked_graph(view)
        tight = solve(adjacent)
        self.assertTrue(verify_plan(tight, adjacent).verified)
        forged = replace(tight, source_constraints_digest=graph.source_constraints_digest,
                         normalized_constraints_digest=graph.normalized_constraints_digest)
        self.assertIn("max_wait", {r["invariant"] for r in verify_plan(forged, graph).violations})

    def test_completed_units_competing_for_one_station_identify_the_blocking_resource(self):
        view = cut(JOB, 2)
        view["processes"]["operations"][-1]["parameters"]["max_wait_s"] = 0
        next(r for r in view["resources"] if r["role"] == "form")["capacity"] = 2
        view["executions"] = [dict(execution_id="done/" + o["order_id"], order_id=o["order_id"], operation_id="form",
                                   resource_id="machine-form", state="completed", completed_quantity=1,
                                   actual_starts_at=stamp(view, 0), actual_ends_at=stamp(view, 60)) for o in view["orders"]]
        plan = solve(checked_graph(view))
        self.assertEqual(plan.status, "INFEASIBLE")
        core = plan.infeasibility_explanation["conflict_set"]
        self.assertIn("max_wait_s", {r["constraint"] for r in core})
        self.assertIn(("resource_non_overlap", "machine-finish"), {(r["constraint"], r["object_id"]) for r in core})
