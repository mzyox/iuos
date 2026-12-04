"""Freeze priority across surplus-unit alternatives and unresolved branches."""

from copy import deepcopy
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from iuos.engine import plan_schedule, verify_plan
from iuos.engine._job_selection import select_jobs
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph
from tests.helpers.isolation_cases import isolation_view


class FreezeSelectionTests(TestCase):
    def test_an_explicit_baseline_preserves_a_unit_after_another_becomes_eligible(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = isolation_view(model, position=None)
                baseline = plan_schedule(checked_graph(view), approval_lead_seconds=0)
                self.assertTrue(baseline.feasible)
                view["units"].append(dict(deepcopy(view["units"][0]), unit_id="aaa-surplus"))
                view["buffers"][0]["resequence_policy"]["max_swap_window"] = len(view["units"])
                graph = checked_graph(view)
                plan = plan_schedule(graph, baseline_plan=baseline, freeze_horizon_s=12, approval_lead_seconds=0)
                self.assertTrue(plan.feasible, plan.status)
                self.assertEqual(plan.frozen_violations_count, 0)
                self.assertEqual(plan.operations, baseline.operations)
                cert = verify_plan(plan, graph, baseline_plan=baseline)
                self.assertTrue(cert.verified, cert.violations)

    def test_unresolved_alternative_prevents_an_unproven_positive_count(self):
        graph = checked_graph(isolation_view(JOB))
        base = plan_schedule(graph, approval_lead_seconds=0)
        unknown = replace(base, operations=(), feasible=False, status="UNKNOWN")
        for locally_proven, expected in ((0, "FEASIBLE"), (1, "UNKNOWN")):
            with self.subTest(count=locally_proven):
                first = replace(base, status="FEASIBLE", frozen_violations_count=locally_proven)
                results = iter((first, unknown))
                with patch("iuos.engine._job_selection._variants", return_value=({}, {})):
                    plan = select_jobs(lambda *args, **kw: next(results), None, graph, None, (), {})
                self.assertEqual(plan.status, expected)
                self.assertEqual(plan.feasible, locally_proven == 0)
                if not plan.feasible:
                    self.assertEqual(plan.operations, ())
