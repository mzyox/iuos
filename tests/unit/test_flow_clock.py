"""A live flow shift may retain MES history but cannot release new work in the past."""

from dataclasses import replace
from datetime import datetime
from unittest import TestCase
from unittest.mock import Mock, patch

from iuos.domain.plan_identity import candidate_id
from iuos.engine import ApprovalCoordinator, plan_schedule, verify_plan
from iuos.engine.verifier import verify_flow_plan
from tests.fakes.coverage_cases import FLOW, checked_graph, cut, stamp
from tests.helpers.marriage_cases import marriage_view


def live_shift(seconds=3600, *, completed=False):
    view = cut(FLOW, 1)
    view["plant"]["wall_clock_bound"] = True
    view["captured_at"] = view["as_of"] = stamp(view, seconds)
    if completed:
        view["executions"] = [dict(execution_id="reported", order_id=view["orders"][0]["order_id"],
                                   operation_id="form", unit_id=view["units"][0]["unit_id"], resource_id="machine-form",
                                   state="completed", completed_quantity=1, starts_at=stamp(view, 0), ends_at=stamp(view, 60),
                                   actual_starts_at=stamp(view, 0), actual_ends_at=stamp(view, 60))]
    return view, checked_graph(view)


class FlowClockTests(TestCase):
    def test_default_cut_and_future_as_of(self):
        view, graph = live_shift()
        for options, seconds in (({}, 3600), (dict(as_of=stamp(view, 3700)), 3700)):
            with self.subTest(seconds=seconds):
                plan = plan_schedule(graph, **options)
                self.assertTrue(plan.wall_clock_bound)
                self.assertEqual(plan.planning_cut_at, graph.synced_at)
                self.assertEqual(plan.as_of, stamp(view, seconds))
                self.assertEqual(plan.flow_result["as_of"], plan.as_of)
                self.assertGreaterEqual(min(op.start_s for op in plan.operations), seconds)
                cert = verify_plan(plan, graph)
                self.assertTrue(cert.verified, cert.violations)

    def test_subsecond_capture_rounds_up(self):
        view, graph = live_shift()
        graph = replace(graph, synced_at=stamp(view, 3600.1))
        plan = plan_schedule(graph)
        self.assertEqual(plan.as_of, stamp(view, 3601))
        self.assertGreaterEqual(min(op.start_s for op in plan.operations), 3601)
        self.assertTrue(verify_plan(plan, graph).verified)

    def test_backdated_request_is_rejected(self):
        view, graph = live_shift()
        with self.assertRaisesRegex(ValueError, "as_of"):
            plan_schedule(graph, as_of=stamp(view, 3599))

    def test_assembly_uses_the_same_cut_and_retains_it_across_freeze_replay(self):
        view = marriage_view(FLOW)
        view["plant"]["wall_clock_bound"] = True
        view["captured_at"] = view["as_of"] = stamp(view, 2)
        graph = checked_graph(view)
        baseline = plan_schedule(graph, as_of=stamp(view, 4), approval_lead_seconds=0)
        plan = plan_schedule(graph, baseline_plan=baseline, freeze_horizon_s=3, approval_lead_seconds=0)
        self.assertEqual(plan.as_of, graph.synced_at)
        self.assertEqual(min(op.start_s for op in plan.operations), 4)
        live = replace(graph, synced_at=stamp(view, 3))
        cert = verify_plan(plan, live, live_recheck=True, baseline_plan=baseline)
        self.assertTrue(cert.verified, cert.violations)

    def test_future_cut_cannot_be_changed_under_the_original_plan_id(self):
        view, graph = live_shift()
        plan = plan_schedule(graph, as_of=stamp(view, 3700))
        earlier = stamp(view, 3650)
        changed = replace(plan, as_of=earlier, flow_result=dict(plan.flow_result, as_of=earlier))
        self.assertFalse(verify_plan(changed, graph).verified)

    def test_replay_rejects_clock_substitution_even_with_consistent_raw_result(self):
        view, graph = live_shift()
        plan = plan_schedule(graph, as_of=stamp(view, 3700))
        earlier = stamp(view, 3599)
        for changed in (replace(plan, wall_clock_bound=False), replace(plan, planning_cut_at=earlier),
                        replace(plan, as_of=earlier, flow_result=dict(plan.flow_result, as_of=earlier)),
                        replace(plan, as_of=None, flow_result=dict(plan.flow_result, as_of=None))):
            forged = replace(changed, plan_id=candidate_id(changed))
            self.assertFalse(verify_plan(forged, graph).verified)
            cert, _ = verify_flow_plan(forged, graph.planning.flow, graph, forged.flow_result)
            self.assertFalse(cert.verified)

    def test_live_recheck_and_ticket_expiration_exclude_completed_history(self):
        view, graph = live_shift(120, completed=True)
        plan = plan_schedule(graph, as_of=stamp(view, 180))
        self.assertEqual(sorted(op.start_s for op in plan.operations), [0, 180])
        live = replace(graph, synced_at=stamp(view, 160))
        fresh = verify_plan(plan, live, live_recheck=True)
        self.assertTrue(fresh.verified, fresh.violations)
        stale = replace(graph, synced_at=stamp(view, 181))
        self.assertFalse(verify_plan(plan, stale, live_recheck=True).verified)
        coordinator = ApprovalCoordinator(Mock(), Mock(), Mock(), graph.plant_namespace, sync_graph=Mock(return_value=live))
        coordinator.register_plan(plan)
        cert = coordinator.register_cert(verify_plan(plan, graph))
        now = int(datetime.fromisoformat(live.synced_at).timestamp())
        with patch("iuos.engine.approval.time", return_value=now):
            ticket = coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
        self.assertEqual(ticket.expires_at_unix, now + 20)
