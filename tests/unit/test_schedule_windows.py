"""Reservations retained by a replan and minute-granular dispatch windows."""

from dataclasses import replace
from datetime import datetime, timedelta
import unittest

from iuos.domain import ExecutionRecord, ScheduleAllocation
from iuos.engine import solve_schedule, sync_semantic_graph, verify_plan
from iuos.engine.saga import _change_records
from tests.fakes.industrial import build_fake_bundle


class ScheduleWindowTests(unittest.TestCase):
    def setUp(self):
        self.shift = datetime.fromisoformat("2026-12-01T08:00:00+00:00")
        self.graph = replace(sync_semantic_graph("plant", build_fake_bundle()), synced_at=self.shift.isoformat())

    def allocation(self, key, order, operation, machine, start, end):
        return ScheduleAllocation(key, order, operation, (machine,),
                                  (self.shift + timedelta(minutes=start)).isoformat(),
                                  (self.shift + timedelta(minutes=end)).isoformat(), start, end)

    def test_only_the_row_replaced_by_dispatch_is_exempt(self):
        old = self.allocation("legacy", "ORD-A", "removed", "M1", 0, 10)
        split = self.allocation("split-a", "ORD-A", "cut", "M1", 10, 20)
        current = self.allocation("split-b", "ORD-A", "cut", "M1", 20, 90)
        graph = replace(self.graph, schedules={row.allocation_id: row for row in (current, old, split)})
        self.assertFalse(verify_plan(solve_schedule(self.graph, ["ORD-A"]), graph).verified)
        plan = solve_schedule(graph, ["ORD-A"])
        self.assertTrue(plan.feasible)
        self.assertEqual(plan.operations[0].start_min, 20)
        self.assertTrue(verify_plan(plan, graph).verified)
        rows, _ = _change_records(plan, graph)
        self.assertEqual(rows[0].allocation_id, current.allocation_id)

    def test_overlapping_existing_reservations_block_only_the_busy_resource(self):
        windows = [self.allocation("one", "old-1", "step", "M2", 0, 80),
                   self.allocation("two", "old-2", "step", "M2", 10, 90),
                   self.allocation("three", "old-3", "step", "M1", 0, 10),
                   self.allocation("four", "old-4", "step", "M1", 5, 20)]
        graph = replace(self.graph, schedules={row.allocation_id: row for row in windows})
        plan = solve_schedule(graph, ["ORD-A"])
        self.assertTrue(plan.feasible)
        self.assertEqual(plan.operations[0].start_min, 20)
        self.assertTrue(verify_plan(plan, graph).verified)

    def test_scoped_replan_reserves_other_orders_actual_occupancy_and_binds_its_revision(self):
        old = self.allocation("other-cut", "ORD-B", "cut", "M1", 0, 2)
        actual_end = (self.shift + timedelta(minutes=23, seconds=15)).isoformat()
        other = ExecutionRecord("other-MES", "ORD-B", "cut", "completed", 1, "M1",
                                actual_starts_at=old.starts_at, actual_ends_at=actual_end)
        ports = build_fake_bundle(allocations=(old,), executions=(other,))
        graph = replace(sync_semantic_graph("plant", ports, order_ids=["ORD-A"]), synced_at=self.shift.isoformat())
        self.assertNotIn(other.execution_id, graph.executions)
        early = solve_schedule(self.graph, ["ORD-A"])
        self.assertFalse(verify_plan(early, graph).verified)
        plan = solve_schedule(graph, ["ORD-A"])
        self.assertTrue(verify_plan(plan, graph).verified)
        self.assertGreaterEqual(plan.operations[0].start_min, 24)
        self.assertIn("occupancy:M1", plan.version_tokens)
        ports.execution.records[other.execution_id] = replace(other, actual_ends_at=old.ends_at)
        fresh = sync_semantic_graph("plant", ports, order_ids=["ORD-A"], resource_ids=["M1"])
        self.assertNotEqual(fresh.version_tokens["occupancy:M1"], plan.version_tokens["occupancy:M1"])

    def test_midshift_uses_remaining_horizon_and_rechecks_start_at_dispatch(self):
        time = self.shift + timedelta(minutes=59, seconds=30)
        graph = replace(self.graph, synced_at=time.isoformat())
        plan = solve_schedule(graph, ["ORD-A"], horizon_min=30)
        self.assertTrue(plan.feasible)
        self.assertEqual((plan.operations[0].start_min, plan.operations[-1].end_min), (60, 90))
        self.assertEqual(plan.makespan_min, 30)
        self.assertFalse(solve_schedule(graph, ["ORD-A"], horizon_min=29).feasible)
        self.assertTrue(verify_plan(plan, graph).verified)
        late = replace(graph, synced_at=(time + timedelta(minutes=2)).isoformat())
        self.assertFalse(verify_plan(plan, late).verified)

    def test_tight_horizon_retains_the_longest_feasible_review(self):
        graph = replace(self.graph, synced_at=(self.shift + timedelta(seconds=10)).isoformat())
        plan = solve_schedule(graph, ["ORD-A"], horizon_min=31)
        self.assertTrue(plan.feasible)
        self.assertEqual((plan.operations[0].start_min, plan.operations[-1].end_min), (2, 32))
        self.assertTrue(verify_plan(plan, graph).verified)

    def test_multiday_plan_writes_minutes_relative_to_each_allocation_shift(self):
        old = self.allocation("busy", "existing", "step", "M1", 0, 1450)
        order = replace(self.graph.orders["ORD-A"], due_minutes=0)
        graph = replace(self.graph, orders={order.order_id: order}, schedules={old.allocation_id: old})
        plan = solve_schedule(graph, ["ORD-A"], horizon_min=1500)
        self.assertTrue(verify_plan(plan, graph).verified)
        cut = plan.operations[0]
        allocation = _change_records(plan, graph)[0][0]
        self.assertEqual(cut.start_min, 1450)
        self.assertEqual((allocation.start_min, allocation.end_min), (10, 30))
        self.assertEqual((allocation.starts_at, allocation.ends_at), (cut.starts_at, cut.ends_at))
