"""A later verification poll must replay the window relative to the original planning time."""

from dataclasses import replace
from unittest import TestCase

from iuos.domain import ScheduleAllocation
from iuos.engine import plan_schedule, verify_plan
from tests.fakes.coverage_cases import JOB, checked_graph, cut, stamp


def shift():
    view = cut(JOB, 1)
    view["plant"]["horizon_s"] = 10
    for row in view["processes"]["operations"]:
        row["duration_s"] = 1
    graph = checked_graph(view)
    return view, replace(graph, synced_at=stamp(view, 0), planning=replace(graph.planning, wall_clock_bound=True))


def closure(view, resource, start, end):
    return dict(resource_id=resource, starts_at=stamp(view, start), ends_at=stamp(view, end), reason="maintenance")


class FreezeReplayTests(TestCase):
    def test_live_poll_does_not_move_the_upper_endpoint(self):
        view, graph = shift()
        options = dict(objective="makespan", approval_lead_seconds=0)
        upstream = closure(view, "machine-form", 0, 3)
        baseline = plan_schedule(graph, ad_hoc_unavailable_windows=[upstream], **options)
        self.assertEqual([op.start_s for op in baseline.operations], [3, 4])
        plan = plan_schedule(graph, baseline_plan=baseline, freeze_horizon_s=4,
                             ad_hoc_unavailable_windows=[upstream, closure(view, "machine-finish", 4, 5)], **options)
        self.assertEqual(plan.frozen_violations_count, 0)
        self.assertEqual([op.start_s for op in plan.operations], [3, 5])
        cert = verify_plan(plan, replace(graph, synced_at=stamp(view, 2)), live_recheck=True)
        self.assertTrue(cert.verified, cert.violations)

    def test_external_occupancy_identifies_the_actual_conflicting_allocation(self):
        view, graph = shift()
        options = dict(objective="makespan", approval_lead_seconds=0)
        baseline = plan_schedule(graph, **options)
        booking = ScheduleAllocation("occupied", "external", "cut", ("machine-form",), stamp(view, 0), stamp(view, 2))
        graph = replace(graph, schedules={booking.allocation_id: booking})
        plan = plan_schedule(graph, baseline_plan=baseline, freeze_horizon_s=1, **options)
        self.assertEqual(plan.frozen_violations_count, 1)
        detail, = plan.frozen_violation_details
        self.assertEqual(detail["reason"], "resource_occupied")
        self.assertIn(booking.allocation_id, detail["evidence"][0]["existing_allocations"])
        self.assertTrue(verify_plan(plan, graph).verified)
