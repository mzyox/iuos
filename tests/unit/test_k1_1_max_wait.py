"""End-to-end maximum-wait contract and bounded CP-SAT/Z3/exhaustive equivalence."""

from dataclasses import replace
from unittest import TestCase

from iuos.engine import plan_schedule, verify_plan
from tests.fakes.coverage_cases import FLOW, JOB
from tests.fakes.coverage_mutations import project, retime, schedule_rows
from tests.helpers.exhaustive_oracle import Slot, feasible, solve
from tests.helpers.max_wait_cases import Cell, graph_for, oracle_problem, z3_optimum


def plan_for(graph):
    return plan_schedule(graph, objective="makespan", approval_lead_seconds=0, allow_tardiness=True)


def assignments(rows):
    return {row["owner"] + row["stage"]: Slot(row["line"], row["wire"]["start_s"], row["wire"]["end_s"])
            for row in rows}


def late_transfer(graph, plan, wait):
    raw, rows = schedule_rows(graph, plan)
    downstream = max((r for r in rows if r["stage"] == "finish"), key=lambda r: r["wire"]["start_s"])
    upstream = next(r for r in rows if r["stage"] == "form" and r["owner"] == downstream["owner"])
    retime(downstream, upstream["wire"]["end_s"] + wait)
    return project(graph, plan, raw, rows), assignments(rows)


class MaximumWaitTests(TestCase):
    def assert_wait_refuted(self, graph, forged):
        cert = verify_plan(forged, graph)
        self.assertFalse(cert.verified)
        self.assertEqual(cert.smt_status, "SAT", cert.violations)
        self.assertIn("max_wait", {row["invariant"] for row in cert.violations})

    def test_75_second_lower_bound_conflicts_with_one_second_upper_bound(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                shape = Cell(count=1, form=60, finish=60, lag=75, wait=1, horizon=360, due=360)
                graph = graph_for(shape, model)
                plan = plan_for(graph)
                self.assertEqual(plan.status, "INFEASIBLE")
                self.assertFalse(plan.feasible)
                diagnosis = plan.infeasibility_explanation
                self.assertEqual(diagnosis["proof_level"], "sufficient")
                self.assertEqual(diagnosis["conflict_set"], diagnosis["sufficient_conflict_set"])
                reasons = {r["constraint"] for r in diagnosis["conflict_set"]}
                self.assertTrue({"min_lag", "max_wait_s"} <= reasons, diagnosis)
                clean = graph_for(replace(shape, wait=75), model)
                feasible_plan = plan_for(clean)
                self.assertTrue(feasible_plan.feasible)
                forged = replace(feasible_plan, source_constraints_digest=graph.source_constraints_digest,
                                 normalized_constraints_digest=graph.normalized_constraints_digest,
                                 version_tokens=graph.version_tokens, snapshot_id=graph.snapshot_id)
                self.assert_wait_refuted(graph, forged)

    def test_75_second_tight_coupling_pushes_upstream_past_downstream_blackout(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                graph = graph_for(Cell(count=1, form=10, finish=5, lag=75, wait=75, closure=100,
                                       horizon=180, due=180), model)
                plan = plan_for(graph)
                self.assertEqual(plan.status, "OPTIMAL")
                self.assertTrue(verify_plan(plan, graph).verified)
                _, rows = schedule_rows(graph, plan)
                times = {r["stage"]: (r["wire"]["start_s"], r["wire"]["end_s"]) for r in rows}
                self.assertEqual(times, {"form": (15, 25), "finish": (100, 105)})
                self.assert_wait_refuted(graph, late_transfer(graph, plan, 76)[0])

    def test_bounded_triangle_matches_exact_feasibility_and_both_objectives(self):
        families = [
            Cell(), Cell(lag=0, wait=0), Cell(lag=2, wait=2, capacity=2),
            Cell(wait=0), Cell(closure=4), Cell(closure=6, wait=1),
            Cell(form=2, finish=1, lag=2, wait=3, capacity=2),
            Cell(horizon=5), Cell(due=2), Cell(count=4, finish=1, wait=3),
            Cell(count=5, finish=1, lag=0, wait=0, horizon=7),
            Cell(form=2, finish=2, lag=0, wait=1), Cell(closure=7, horizon=8),
        ]
        for cell in families:
            with self.subTest(cell=cell):
                problem = oracle_problem(cell)
                optimum = solve(problem)
                score = (optimum.tardiness, optimum.makespan) if optimum else None
                self.assertEqual(z3_optimum(cell), score)
                for model in (JOB, FLOW):
                    with self.subTest(model=model):
                        graph = graph_for(cell, model)
                        plan = plan_for(graph)
                        self.assertEqual(plan.status, "OPTIMAL" if optimum else "INFEASIBLE")
                        self.assertEqual(plan.feasible, bool(optimum))
                        if optimum:
                            self.assertEqual((plan.total_tardiness_s, plan.makespan_s), score)
                            cert = verify_plan(plan, graph)
                            self.assertTrue(cert.verified, cert.violations)
                            self.assertEqual(cert.smt_status, "UNSAT")
                            _, rows = schedule_rows(graph, plan)
                            self.assertTrue(feasible(problem, assignments(rows)))
                            forged, changed = late_transfer(graph, plan, cell.wait + 1)
                            self.assertFalse(feasible(problem, changed))
                            self.assert_wait_refuted(graph, forged)
