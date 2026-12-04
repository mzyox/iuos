"""Independent integer enumeration of four stable rescheduling objectives."""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from iuos.engine import plan_schedule, verify_plan
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph, parallel, stamp
from tests.helpers.exhaustive_oracle import Slot, feasible, solve
from tests.helpers.oracle_stability import StableObjective
from tests.unit.test_k2_1_freeze_window import BACKUP, DOWN, FINISH, FORM, ORDER, RUSH, UP, cell, close, reference, schedule, slots


STAGES = ("frozen_violations", "weighted_tardiness", "plan_perturbation", "efficiency")
WEIGHTS = dict(alpha=5, beta=2, gamma=3)


def due(view, order_id, second, weight=1):
    order = next(r for r in view["orders"] if r["order_id"] == order_id)
    order.update(due_s=second, due_at=stamp(view, second), tardiness_weight=weight)


def reversal(model):
    old, new = cell(model, rush=True), cell(model, rush=True)
    for view in (old, new):
        view["buffers"][0].update(kind="random_access", resequence_policy={"allow_resequence": True, "max_swap_window": 2})
    due(old, ORDER, 2)
    due(old, RUSH, 8)
    baseline = schedule(checked_graph(old))
    anchors = {UP: Slot(FORM, 0, 1), DOWN: Slot(FINISH, 1, 2),
               f"{RUSH}/form": Slot(FORM, 1, 2), f"{RUSH}/finish": Slot(FINISH, 2, 3)}
    if slots(baseline) != anchors:
        raise AssertionError("Old shift did not satisfy the two-second delivery promise")
    due(new, ORDER, 8)
    due(new, RUSH, 2, weight=5)
    problem = replace(reference(anchors, rush=True), deadlines={ORDER: 8, RUSH: 2}, weights={RUSH: 5},
                      hard_deadlines=False)
    return checked_graph(new), baseline, problem


def stable(graph, baseline=None, **kwargs):
    return plan_schedule(graph, objective="reschedule_stable", baseline_plan=baseline, approval_lead_seconds=0, **kwargs)


class LexicographicStabilityTests(TestCase):
    def check_triangle(self, model, graph, baseline, problem, expected, *, tolerance=0, cost=lambda slots: 0,
                       weights=None, **options):
        weights = WEIGHTS if weights is None else weights
        stage_for = {key: key.split("/")[1] for key in problem.baseline}
        stage_for.update({t.id: t.id.split("/")[1] for t in problem.tasks})
        objective = StableObjective(model == FLOW, stage_for, tolerance=tolerance, cost=cost, **weights)
        answer = solve(problem, objective=objective)
        self.assertEqual(answer.stage_values, expected)
        plan = stable(graph, baseline, retention_tolerance_s=tolerance, freeze_horizon_s=problem.freeze_horizon_s,
                      **weights, **options)
        self.assertEqual(plan.status, "OPTIMAL", plan.infeasibility_explanation)
        self.assertTrue(feasible(problem, slots(plan)))
        cert = verify_plan(plan, graph, baseline_plan=baseline)
        self.assertTrue(cert.verified, cert.violations)
        self.assertEqual(cert.smt_status, "UNSAT")
        ledger = plan.lexicographic_stages
        self.assertEqual(tuple(row["stage_name"] for row in ledger), STAGES)
        for row, value in zip(ledger, expected, strict=True):
            self.assertEqual((row["status"], row["objective_value"], row["best_bound"], row["gap_pct"]),
                             ("OPTIMAL", value, value, 0.0))
        computed = objective.metrics(problem, slots(plan))
        for key, value in computed.items():
            self.assertEqual(plan.stability_metrics[key], value, key)
        self.assertEqual(plan.solver_quality["optimality_gap_pct"], 0.0)
        return plan

    def test_freeze_then_weighted_delivery_then_perturbation_then_efficiency(self):
        for model in (JOB, FLOW):
            graph, baseline, problem = reversal(model)
            with self.subTest(model=model, freeze=True):
                plan = self.check_triangle(model, graph, baseline, replace(problem, freeze_horizon_s=1),
                                           (0, 5, 0, 3), allow_tardiness=True)
                self.assertEqual(slots(plan), problem.baseline)
            with self.subTest(model=model, freeze=False):
                plan = self.check_triangle(model, graph, baseline, problem, (0, 0, 20, 3), allow_tardiness=True)
                self.assertEqual(plan.stability_metrics["sequence_displacement_l1"], 4)
                self.assertEqual(plan.stability_metrics["plan_retention_rate"], 0)
            with self.subTest(model=model, tolerance=1):
                plan = self.check_triangle(model, graph, baseline, problem, (0, 0, 20, 3), tolerance=1,
                                           allow_tardiness=True)
                self.assertEqual(plan.stability_metrics["plan_retention_rate"], int(model == JOB))

    def test_stability_preserves_idle_time_a_faster_schedule_would_remove(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                old = cell(model)
                close(old, 0, 0, 3)
                baseline = schedule(checked_graph(old))
                graph = checked_graph(cell(model))
                problem = reference({UP: Slot(FORM, 3, 4), DOWN: Slot(FINISH, 4, 5)})
                plan = self.check_triangle(model, graph, baseline, problem, (0, 0, 0, 5))
                self.assertEqual(slots(plan), problem.baseline)
                self.assertEqual(schedule(graph).makespan_s, 2)

    def test_missing_baseline_has_no_retention_denominator_or_added_count(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                plan = self.check_triangle(model, checked_graph(cell(model)), None, reference({}), (0, 0, 0, 2))
                self.assertFalse(plan.has_baseline)
                self.assertIsNone(plan.stability_metrics["plan_retention_rate"])

    def test_completed_cancelled_and_newly_added_instances_are_outside_comparison(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                _, baseline, _ = reversal(model)
                new = cell(model, rush=True)
                replacement = "new-order"
                new["orders"][1].update(order_id=replacement, due_s=8, due_at=stamp(new, 8))
                new["units"][1]["order_id"] = replacement
                for prefix in ("order", "schedule", "execution"):
                    new["revisions"][f"{prefix}:{replacement}"] = new["revisions"].pop(f"{prefix}:{RUSH}")
                close(new, 1, 1, 2)
                done = dict(execution_id="actual-form", order_id=ORDER, operation_id="form", state="completed",
                            completed_quantity=1, resource_id=FORM, actual_starts_at=stamp(new, 0),
                            actual_ends_at=stamp(new, 1))
                if model == FLOW:
                    done["unit_id"] = new["units"][0]["unit_id"]
                new["executions"] = [done]
                graph = checked_graph(new)
                plan = stable(graph, baseline, as_of=stamp(new, 1))
                cert = verify_plan(plan, graph, baseline_plan=baseline)
                self.assertTrue(cert.verified, cert.violations)
                m = plan.stability_metrics
                self.assertEqual((m["comparable_instances_count"], m["removed_instances_count"],
                                  m["added_instances_count"]), (1, 2, 2))
                self.assertEqual((m["start_time_shift_l1_s"], m["max_start_time_shift_s"]), (1, 1))
                self.assertEqual(m["plan_retention_rate"], int(model == FLOW))

    def test_reassignment_cost_counts_once_and_efficiency_includes_energy_or_changeover(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = cell(model)
                baseline = schedule(checked_graph(view))
                parallel(view)
                close(view, 0, 0, 8)
                if model == FLOW:
                    view["processes"]["sequence_setup"]["form"]["type"]["type"]["cost"] = 7
                graph = checked_graph(view)
                if model == JOB:
                    backup = replace(graph.resources[BACKUP], metrics={"cycle_cost": 0.07})
                    graph = replace(graph, resources={**graph.resources, BACKUP: backup})
                problem = reference({UP: Slot(FORM, 0, 1), DOWN: Slot(FINISH, 1, 2)}, freeze=1,
                                    backup=True, outage=((FORM, 0, 8),))
                plan = self.check_triangle(model, graph, baseline, problem, (1, 0, 5, 9),
                                           cost=lambda actual: 7 * int(actual[UP].station == BACKUP))
                self.assertEqual(plan.stability_metrics["resource_reassignments_count"], 1)
                self.assertEqual(plan.stability_metrics["sequence_displacement_l1"], 0)

    def test_changing_the_reassignment_weight_switches_the_optimal_machine(self):
        for model in (JOB, FLOW):
            view = cell(model)
            baseline = schedule(checked_graph(view))
            parallel(view)
            close(view, 0, 0, 1)
            graph = checked_graph(view)
            problem = reference({UP: Slot(FORM, 0, 1), DOWN: Slot(FINISH, 1, 2)}, backup=True, outage=((FORM, 0, 1),))
            for alpha, optimal_perturbation, finish, machine in ((5, 5, 2, BACKUP), (7, 6, 3, FORM)):
                with self.subTest(model=model, alpha=alpha):
                    plan = self.check_triangle(model, graph, baseline, problem, (0, 0, optimal_perturbation, finish),
                                               weights={**WEIGHTS, "alpha": alpha})
                    self.assertEqual(slots(plan)[UP].station, machine)

    def test_stage_three_timeout_retains_the_real_incumbent_with_a_reported_open_bound(self):
        from iuos.engine import _stable_search

        run_stage = _stable_search._run_stage
        class Incumbent:
            best_objective_bound = 0

            def __init__(self, actual, remaining):
                self.actual, self.wall_time = actual, remaining

            def __getattr__(self, name):
                return getattr(self.actual, name)

        for model in (JOB, FLOW):
            with self.subTest(model=model):
                graph, baseline, _ = reversal(model)
                calls = []
                def timeout(cp, model, remaining):
                    solver, status = run_stage(cp, model, remaining)
                    calls.append(status)
                    return (Incumbent(solver, remaining), cp.FEASIBLE) if len(calls) == 3 else (solver, status)
                with patch.object(_stable_search, "_run_stage", timeout):
                    plan = stable(graph, baseline, allow_tardiness=True, **WEIGHTS)
                self.assertEqual(len(calls), 3)
                self.assertTrue(plan.feasible)
                self.assertEqual(plan.status, "FEASIBLE")
                ledger = [(s["status"], s["objective_value"], s["best_bound"], s["gap_pct"]) for s in plan.lexicographic_stages]
                self.assertEqual(ledger, [("OPTIMAL", 0, 0, 0.), ("OPTIMAL", 0, 0, 0.),
                                          ("FEASIBLE", 20, 0, 100.), ("NOT_RUN", None, None, None)])
                self.assertEqual(plan.solver_quality["optimality_gap_pct"], 100.)
                cert = verify_plan(plan, graph, baseline_plan=baseline)
                self.assertTrue(cert.verified, cert.violations)

    def test_exhausted_first_stage_has_no_incumbent_to_certify(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                graph, baseline, _ = reversal(model)
                plan = stable(graph, baseline, max_solve_seconds=1e-9)
                self.assertFalse(plan.feasible)
                self.assertEqual(plan.status, "UNKNOWN")
                self.assertEqual([s["status"] for s in plan.lexicographic_stages],
                                 ["UNKNOWN", "NOT_RUN", "NOT_RUN", "NOT_RUN"])
                for row in plan.lexicographic_stages:
                    self.assertEqual((row["objective_value"], row["best_bound"], row["gap_pct"]), (None, None, None))
                self.assertIsNone(plan.solver_quality["optimality_gap_pct"])
                self.assertFalse(verify_plan(plan, graph, baseline_plan=baseline).verified)

    def test_each_metric_and_value_is_recounted_even_for_self_consistent_plan_ids(self):
        from iuos.domain.plan_identity import candidate_id

        for model in (JOB, FLOW):
            graph, baseline, _ = reversal(model)
            plan = stable(graph, baseline, allow_tardiness=True, **WEIGHTS)
            def check(forged):
                if model == FLOW:
                    raw = dict(forged.flow_result)
                    for field in ("stability_metrics", "lexicographic_stages", "solver_quality"):
                        if field in raw:
                            raw[field] = getattr(forged, field)
                    forged = replace(forged, flow_result=raw)
                cert = verify_plan(replace(forged, plan_id=candidate_id(forged)), graph, baseline_plan=baseline)
                self.assertFalse(cert.verified)
            for name, value in plan.stability_metrics.items():
                with self.subTest(model=model, metric=name):
                    check(replace(plan, stability_metrics={**plan.stability_metrics, name: 1 if value == 0 else 0}))
            for stage in range(4):
                with self.subTest(model=model, stage=stage):
                    ledger = [dict(s) for s in plan.lexicographic_stages]
                    ledger[stage]["objective_value"] += 1
                    ledger[stage]["best_bound"] += 1
                    check(replace(plan, lexicographic_stages=ledger))
            ledger = [dict(s) for s in plan.lexicographic_stages]
            ledger[2]["best_bound"] = ledger[2]["objective_value"] + 1
            check(replace(plan, lexicographic_stages=ledger))

    def test_changing_solver_elapsed_time_preserves_all_three_digests(self):
        from tests.helpers.plan_digest_cases import check_deterministic_digests
        check_deterministic_digests(self, objective="reschedule_stable")
