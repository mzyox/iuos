"""Boundary checks for stable rescheduling requests and the concrete objective ledger."""

from dataclasses import replace
from unittest import TestCase

from iuos.app.mcp_server import _tool_arguments
from iuos.engine import plan_schedule, verify_plan
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph, cut


class StableRequestAudit(TestCase):
    def test_legacy_objectives_report_the_same_comparisons_without_running_the_four_stages(self):
        for model in (JOB, FLOW):
            graph = checked_graph(cut(model, 1))
            first = plan_schedule(graph)
            self.assertIsNone(first.stability_metrics["plan_retention_rate"])
            plan = plan_schedule(graph, baseline_plan=first)
            self.assertEqual(plan.stability_metrics["plan_retention_rate"], 1)
            self.assertFalse(plan.lexicographic_stages)
            self.assertEqual(plan.solver_quality["optimality_gap_pct"], 0)
            invalid = replace(first, solver_quality=dict(optimality_gap_pct=-14.0))
            self.assertFalse(verify_plan(invalid, graph).verified)

    def test_flow_rejects_a_contradictory_internal_stage_ledger(self):
        from iuos.domain.plan_identity import candidate_id
        graph = checked_graph(cut(FLOW, 1))
        plan = plan_schedule(graph, objective="reschedule_stable")
        rows = tuple(dict(row, objective_value=12345) for row in plan.lexicographic_stages)
        changed = replace(plan, flow_result={**plan.flow_result, "lexicographic_stages": rows})
        self.assertFalse(verify_plan(replace(changed, plan_id=candidate_id(changed)), graph).verified)

    def test_full_scope_counts_a_cancelled_frozen_order_while_order_filter_excludes_it(self):
        from tests.unit.test_k2_1_freeze_window import ORDER, cell, schedule
        for model in (JOB, FLOW):
            baseline = schedule(checked_graph(cell(model, rush=True)))
            graph = checked_graph(cell(model))
            for scope, removed in [(None, 2), ([ORDER], 0)]:
                plan = plan_schedule(graph, scope, objective="reschedule_stable", freeze_horizon_s=8, baseline_plan=baseline)
                self.assertEqual(plan.stability_metrics["removed_instances_count"], removed)
                self.assertEqual(plan.lexicographic_stages[0]["objective_value"], removed)
                self.assertTrue(verify_plan(plan, graph).verified)

    def test_public_parameters_and_nonnegative_integer_weights(self):
        options = dict(objective="reschedule_stable", alpha=0, beta=2, gamma=3, retention_tolerance_s=4)
        self.assertEqual(_tool_arguments("iuos_plan_schedule", options), options)
        for field, value in [("alpha", True), ("beta", -1), ("gamma", 1.5), ("retention_tolerance_s", -2)]:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                plan_schedule(checked_graph(cut(JOB, 1)), **{**options, field: value})

    def test_invalid_minimization_bounds_and_gaps_are_rejected(self):
        for model in (JOB, FLOW):
            graph = checked_graph(cut(model, 1))
            plan = plan_schedule(graph, objective="reschedule_stable")
            self.assertTrue(verify_plan(plan, graph).verified)
            for mutation in (dict(best_bound=1), dict(gap_pct=42.), dict(objective_value=True)):
                with self.subTest(model=model, mutation=mutation):
                    first, *later = plan.lexicographic_stages
                    ledger = (dict(first, **mutation), *later)
                    self.assertFalse(verify_plan(replace(plan, lexicographic_stages=ledger), graph).verified)

    def test_graph_baseline_and_explicit_baseline_agree_outside_freeze(self):
        from tests.unit.test_k2_1_freeze_window import aps_rows
        for model in (JOB, FLOW):
            view = cut(model, 1)
            baseline = plan_schedule(checked_graph(view), approval_lead_seconds=0)
            explicit = plan_schedule(checked_graph(view), objective="reschedule_stable", baseline_plan=baseline)
            view["schedules"] = aps_rows(baseline)
            graph = checked_graph(view)
            saved = plan_schedule(graph, objective="reschedule_stable")
            self.assertEqual(saved.stability_metrics, explicit.stability_metrics)
            self.assertEqual(saved.stability_metrics["plan_retention_rate"], 1.)
            self.assertEqual(saved.stability_metrics["start_time_shift_l1_s"], 0)
            self.assertTrue(verify_plan(saved, graph).verified)
