"""Second-accurate job-shop and verifier regression tests."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest import TestCase

from iuos.domain import (
    ExecutionRecord, InterStageBuffer, MaterialDemand, MaterialSupply, PlanningSpec, ScheduleAllocation, TimePhasedMaterials,
)
from iuos.engine import diagnose_material_shortages, plan_schedule, sync_semantic_graph, verify_plan
from tests.fakes.industrial import build_fake_bundle


def stamp(second):
    return (datetime(2026, 2, 1, 8, tzinfo=UTC) + timedelta(seconds=second)).isoformat()


def move(op, start):
    end = start + op.duration_s
    return replace(op, starts_at=stamp(start), ends_at=stamp(end), start_s=start, end_s=end)


def solve(graph, **kwargs):
    return plan_schedule(graph, approval_lead_seconds=0, **kwargs)


class JobSecondsTests(TestCase):
    def setUp(self):
        base = sync_semantic_graph("job-test", build_fake_bundle())
        process = base.processes["PROC-A"]
        cut, inspect = process.operations
        route = replace(process, operations=(replace(cut, duration_s=11),
                                            replace(inspect, duration_s=7, min_lag_s=13)))
        self.graph = replace(base, processes={"PROC-A": route},
                             planning=PlanningSpec(shift_started_at=stamp(0), horizon_s=300))
        self.single = replace(self.graph, orders={"ORD-A": self.graph.orders["ORD-A"]})

    def assert_rejected(self, plan, graph, kind):
        cert = verify_plan(plan, graph)
        self.assertFalse(cert.verified)
        self.assertIn(kind, {row["invariant"] for row in cert.violations})

    def test_exact_duration_minimum_lag_and_coverage(self):
        plan = solve(self.single)
        self.assertEqual([(op.start_s, op.end_s) for op in plan.operations], [(0, 11), (24, 31)])
        self.assertEqual(plan.makespan_s, 31)
        self.assertTrue(verify_plan(plan, self.single).verified)
        first, last = plan.operations
        self.assert_rejected(replace(plan, operations=(first, move(last, 23))), self.single, "min_lag")
        self.assert_rejected(replace(plan, operations=(first, replace(last, end_s=32))), self.single, "timing")
        both = solve(self.graph)
        self.assert_rejected(replace(both, operations=plan.operations), self.graph, "plan_scope")

    def test_deadline_conflict_exact_threshold_and_weighted_soft_minimum(self):
        order = replace(self.single.orders["ORD-A"], due_s=30, tardiness_weight=5)
        graph = replace(self.single, orders={"ORD-A": order})
        hard = solve(graph, diagnose_thresholds=True)
        self.assertEqual(hard.status, "INFEASIBLE")
        self.assertIn("ORD-A", {row["object_id"] for row in hard.infeasibility_explanation["sufficient_conflict_set"]})
        self.assertEqual(hard.critical_thresholds[0]["earliest_feasible_due_s"], 31)
        self.assertTrue(solve(replace(graph, orders={"ORD-A": replace(order, due_s=31)})).feasible)
        soft = solve(graph, allow_tardiness=True)
        self.assertEqual(dict(soft.tardiness_s), {"ORD-A": 1})
        self.assertEqual(soft.total_tardiness_s, 5)
        self.assertTrue(verify_plan(soft, graph).verified)
        self.assert_rejected(replace(soft, tardiness_s={"ORD-A": 0}), graph, "tardiness")
        self.assert_rejected(replace(soft, total_tardiness_s=1), graph, "tardiness")

    def test_outage_is_retained_checked_and_explains_infeasibility(self):
        outage = dict(resource_id="M1", starts_at=stamp(0), ends_at=stamp(17), reason="inspection")
        plan = solve(self.single, ad_hoc_unavailable_windows=[outage])
        self.assertEqual(plan.operations[0].start_s, 17)
        self.assertTrue(verify_plan(plan, self.single).verified)
        earlier = solve(self.single)
        self.assert_rejected(replace(plan, operations=earlier.operations), self.single, "resource_available")
        blocked = solve(self.single, ad_hoc_unavailable_windows=[outage], horizon_s=47)
        reasons = blocked.infeasibility_explanation["sufficient_conflict_set"]
        self.assertIn(("unavailable_windows", "M1"), {(r["constraint"], r["object_id"]) for r in reasons})

    def test_rack_forces_upstream_delay_before_late_receipt(self):
        spec = self.graph.planning
        materials = TimePhasedMaterials(
            tuple(MaterialDemand(oid, "inspect", "part", 1) for oid in self.graph.orders),
            (MaterialSupply("late", "part", 61, 2),))
        graph = replace(self.graph, planning=replace(spec, time_phased_materials=materials,
                        inter_stage_buffers=(InterStageBuffer("rack", "cut", "inspect", 1),)))
        plan = solve(graph)
        self.assertTrue(plan.feasible, plan.rejected_candidates)
        self.assertTrue(verify_plan(plan, graph).verified)
        cut, inspect = ([op for op in plan.operations if op.operation_id == name] for name in ("cut", "inspect"))
        self.assertGreaterEqual(cut[1].end_s, inspect[0].start_s)
        self.assertGreaterEqual(inspect[0].start_s, 61)
        early = (move(cut[0], 0), move(cut[1], 11), *inspect)
        self.assert_rejected(replace(plan, operations=early), graph, "finite_buffer")
        delayed = replace(materials, supplies=(MaterialSupply("late", "part", 301, 2),))
        blocked = replace(graph, planning=replace(graph.planning, time_phased_materials=delayed))
        self.assert_rejected(plan, blocked, "time_phased_material")
        result = solve(blocked)
        self.assertEqual(result.status, "INFEASIBLE")
        self.assertIn("late", {r["object_id"] for r in result.infeasibility_explanation["sufficient_conflict_set"]})
        missing, = result.material_shortages
        self.assertEqual(missing["shortage_qty"], 2)
        self.assertEqual(missing["latest_consume_s"], 293)
        self.assertEqual(missing["orders"], ("ORD-A", "ORD-B"))
        self.assertEqual(missing["next_supply"]["id"], "late")

    def test_locked_actual_second_and_issue_once_while_running(self):
        done = ExecutionRecord("finished", "ORD-A", "cut", "completed", 1, "M1", "old",
                               actual_starts_at=stamp(1), actual_ends_at=stamp(9))
        active = ExecutionRecord("active", "ORD-B", "cut", "running", 0, "M1", "old", stamp(9), stamp(20),
                                 actual_starts_at=stamp(10))
        materials = TimePhasedMaterials(
            tuple(MaterialDemand(oid, "cut", "part", 1) for oid in self.graph.orders),
            (MaterialSupply("first", "part", 1, 1), MaterialSupply("second", "part", 10, 1)))
        graph = replace(self.graph, executions={"finished": done, "active": active},
                        planning=replace(self.graph.planning, time_phased_materials=materials))
        plan = solve(graph, as_of=stamp(12))
        cert = verify_plan(plan, graph)
        self.assertTrue(cert.verified)
        ledger = cert.materials["part"]
        self.assertEqual((ledger["historical_issued"], ledger["pending_demand"], ledger["closing_balance"]), (2, 0, 0))
        self.assertEqual([(op.start_s, op.end_s) for op in plan.operations[:2]], [(1, 9), (10, 21)])
        self.assertEqual([op.start_s for op in plan.operations[2:]], [22, 34])
        overlap = replace(graph, executions={"finished": done, "active": replace(active, actual_starts_at=stamp(8))})
        self.assertEqual(solve(overlap, as_of=stamp(12)).status, "INFEASIBLE")
        self.assert_rejected(plan, overlap, "execution_progress")


    def test_weighted_objective_and_input_validation(self):
        orders = {oid: replace(order, due_s=31, tardiness_weight=2 if oid == "ORD-B" else 1)
                  for oid, order in self.graph.orders.items()}
        graph = replace(self.graph, orders=orders)
        plan = solve(graph, allow_tardiness=True, max_solve_seconds=2)
        self.assertEqual(plan.status, "OPTIMAL")
        self.assertEqual(plan.tardiness_s, {"ORD-A": 11, "ORD-B": 0})
        self.assertEqual(plan.total_tardiness_s, 11)
        self.assertLess(plan.solver_seconds, 2)
        self.assertTrue(verify_plan(plan, graph).verified)
        for bad in (0, -1, 1.5, True):
            order = replace(orders["ORD-A"], tardiness_weight=bad)
            with self.assertRaisesRegex(ValueError, "tardiness_weight"):
                solve(replace(graph, orders={"ORD-A": order}), allow_tardiness=True)

    def test_reverse_deadline_accounts_for_every_duration_and_lag(self):
        materials = TimePhasedMaterials((MaterialDemand("ORD-A", "cut", "part", 1),),
                                        (MaterialSupply("incoming", "part", 270, 1),))
        graph = replace(self.single, planning=replace(self.single.planning, time_phased_materials=materials))
        plan = solve(graph)
        self.assertEqual(plan.status, "INFEASIBLE")
        self.assertEqual(plan.material_shortages[0]["latest_consume_s"], 269)
        on_time = replace(materials, supplies=(replace(materials.supplies[0], available_s=269),))
        feasible = solve(replace(graph, planning=replace(graph.planning, time_phased_materials=on_time)))
        self.assertEqual(feasible.operations[-1].end_s, 300)


    def test_late_completed_job_preserves_facts_and_explains_missed_deadline(self):
        first = ExecutionRecord("one", "ORD-A", "cut", "completed", 1, "M1", "v1",
                                actual_starts_at=stamp(0), actual_ends_at=stamp(10))
        last = ExecutionRecord("two", "ORD-A", "inspect", "completed", 1, "M3", "v1",
                               actual_starts_at=stamp(23), actual_ends_at=stamp(32))
        order = replace(self.single.orders["ORD-A"], due_s=31)
        graph = replace(self.single, orders={"ORD-A": order}, executions={"one": first, "two": last})
        hard = solve(graph, as_of=stamp(35))
        self.assertEqual(hard.status, "INFEASIBLE")
        core = hard.infeasibility_explanation["sufficient_conflict_set"]
        self.assertEqual({row["constraint"] for row in core}, {"hard_deadline", "execution_locks"})
        soft = solve(graph, as_of=stamp(35), allow_tardiness=True)
        self.assertEqual(soft.tardiness_s, {"ORD-A": 1})
        self.assertTrue(verify_plan(soft, graph).verified)
        self.assert_rejected(replace(soft, allow_tardiness=False, tardiness_s={}, total_tardiness_s=0), graph, "deadline")

    def test_early_order_cannot_reuse_opening_stock_issued_to_later_order(self):
        done = ExecutionRecord("done", "ORD-B", "cut", "completed", 1, "M1", "v1",
                               actual_starts_at=stamp(5), actual_ends_at=stamp(16))
        requirements = tuple(MaterialDemand(oid, "cut", "part", 1) for oid in self.graph.orders)
        materials = TimePhasedMaterials(requirements, (MaterialSupply("opening", "part", 0, 1),
                                                       MaterialSupply("late", "part", 30, 1)))
        orders = dict(self.graph.orders)
        orders["ORD-A"] = replace(orders["ORD-A"], due_s=60)
        graph = replace(self.graph, orders=orders, executions={"done": done},
                        planning=replace(self.graph.planning, time_phased_materials=materials))
        shortage, = diagnose_material_shortages(graph)
        self.assertEqual((shortage["orders"], shortage["latest_consume_s"], shortage["shortage_qty"]),
                         (["ORD-A"], 29, 1))
        blocked = solve(graph, as_of=stamp(17))
        self.assertEqual(blocked.status, "INFEASIBLE")
        detail, = blocked.material_shortages
        self.assertEqual((detail["consumed"], detail["available_qty"], detail["orders"]), (1, 0, ("ORD-A",)))
        soft = solve(graph, as_of=stamp(17), allow_tardiness=True)
        self.assertEqual(soft.tardiness_s["ORD-A"], 1)
        cert = verify_plan(soft, graph)
        self.assertTrue(cert.verified)
        ledger = cert.materials["part"]
        self.assertEqual((ledger["historical_issued"], ledger["pending_demand"], ledger["closing_balance"]), (1, 1, 0))

    def test_resource_capacity_is_shared_across_orders(self):
        resources = {rid: replace(resource, capacity=2) for rid, resource in self.graph.resources.items()}
        graph = replace(self.graph, resources=resources)
        plan = solve(graph)
        self.assertEqual(plan.makespan_s, 31)
        self.assertTrue(verify_plan(plan, graph).verified)
        self.assert_rejected(plan, self.graph, "non_overlap")

    def test_external_execution_replaces_its_estimate_on_a_pooled_resource(self):
        booking = ScheduleAllocation("aps", "other", "cut", ("M1",), stamp(0), stamp(50))
        actual = ExecutionRecord("done", "other", "cut", "completed", 1, "M1", "v1",
                                 actual_starts_at=stamp(0), actual_ends_at=stamp(23))
        resources = dict(self.single.resources)
        resources["M1"] = replace(resources["M1"], capacity=2)
        graph = replace(self.single, resources=resources, schedules={"aps": booking}, shared_executions=(actual,))
        plan = solve(graph)
        self.assertEqual(plan.operations[0].start_s, 0)
        self.assertTrue(verify_plan(plan, graph).verified)
        one = replace(graph, resources=self.single.resources)
        self.assertEqual(solve(one).operations[0].start_s, 23)
        self.assert_rejected(plan, one, "non_overlap")
