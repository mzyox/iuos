"""Rescheduling bounds across mutually exclusive admissions and component assignments."""

from copy import deepcopy
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from iuos.engine import plan_schedule, verify_plan
from iuos.engine._stable_branches import BranchBounds
from iuos.engine._stable_search import STAGES, stage_row
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph
from tests.helpers.isolation_cases import isolation_view
from tests.helpers.substitute_cases import substitute_view


def closed(vector):
    return tuple(stage_row(name, "OPTIMAL", value, value) for name, value in zip(STAGES, vector, strict=True))


class BranchBoundTests(TestCase):
    def test_only_branches_tied_on_proven_prefix_can_contribute_later_bounds(self):
        winner = (0, 1, 3, 6)
        bounds = BranchBounds()
        bounds.record("OPTIMAL", closed(winner))
        bounds.record("OPTIMAL", closed((1, 0, 0, 2)))
        bounds.record("OPTIMAL", closed((0, 2, 0, 4)))
        self.assertEqual(bounds.merge(winner, closed(winner), True), ("OPTIMAL", closed(winner)))
        status, ledger = bounds.merge(winner, closed(winner), False)
        self.assertEqual(status, "FEASIBLE")
        self.assertEqual([row["status"] for row in ledger], ["OPTIMAL", "FEASIBLE", "FEASIBLE", "FEASIBLE"])
        self.assertEqual([row["best_bound"] for row in ledger], [0, 0, 0, 0])
        self.assertEqual(tuple(row["objective_value"] for row in ledger), winner)

    def test_unknown_then_infeasible_returns_an_unknown_global_outcome(self):
        graph = checked_graph(isolation_view(JOB))
        unresolved = plan_schedule(graph, objective="reschedule_stable", max_solve_seconds=0.000001)
        self.assertEqual(unresolved.status, "UNKNOWN")
        local = (stage_row(STAGES[0], "INFEASIBLE"), *[stage_row(name) for name in STAGES[1:]])
        failure = replace(unresolved, status="INFEASIBLE", lexicographic_stages=local,
                          infeasibility_explanation={"conflict_set": []})
        with (patch("iuos.engine._job_selection._variants", return_value=({}, {})),
              patch("iuos.engine._job_solver._solve_job", side_effect=(unresolved, failure))):
            result = plan_schedule(graph, objective="reschedule_stable")
        self.assertEqual(result.status, "UNKNOWN")
        self.assertFalse(result.feasible)
        self.assertEqual([row["status"] for row in result.lexicographic_stages], ["UNKNOWN", *(["NOT_RUN"] * 3)])

    def test_both_strategies_project_global_objectives_for_substitute_components(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = substitute_view(model)
                view["units"].append(dict(deepcopy(view["units"][0]), unit_id="other-battery"))
                graph = checked_graph(view)
                plan = plan_schedule(graph, objective="reschedule_stable", approval_lead_seconds=0)
                self.assertTrue(plan.assembly_rebindings)
                self.assertEqual(plan.status, "OPTIMAL")
                self.assertEqual(plan.lexicographic_stages, closed((0, 0, 0, 6)))
                cert = verify_plan(plan, graph)
                self.assertTrue(cert.verified, cert.violations)
