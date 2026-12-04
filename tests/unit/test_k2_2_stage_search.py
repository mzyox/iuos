"""Controlled search limits exercise the four-stage ledger with real CP-SAT incumbents."""

from time import monotonic
from unittest import TestCase
from unittest.mock import patch

from iuos.engine import _stable_search
from iuos.engine.solver import cp_model


class StageSearchTests(TestCase):
    def test_timeout_with_previous_incumbent_marks_current_stage_and_stops(self):
        model = cp_model.CpModel()
        value = model.new_int_var(3, 5, "value")
        real = _stable_search._run_stage
        hints = []

        def limit(cp, current, remaining):
            hints.append(len(current.proto.solution_hint.vars))
            if len(hints) == 3:
                solver = cp.CpSolver()
                solver.parameters.max_time_in_seconds = 0
                return solver, solver.solve(current)
            return real(cp, current, remaining)

        with patch.object(_stable_search, "_run_stage", side_effect=limit):
            solver, status, stages = _stable_search.stable_search(
                cp_model, model, (0, 0, value, value), monotonic() + 2)
        self.assertEqual(status, cp_model.FEASIBLE)
        self.assertEqual([s["status"] for s in stages], ["OPTIMAL", "OPTIMAL", "FEASIBLE", "NOT_RUN"])
        self.assertEqual(stages[2]["objective_value"], solver.value(value))
        self.assertLess(stages[2]["best_bound"], solver.value(value))
        self.assertEqual(hints[0], 0)
        self.assertTrue(all(n > 0 for n in hints[1:]))
        self.assertIsNone(stages[3]["objective_value"])

    def test_initial_timeout_has_no_incumbent(self):
        model = cp_model.CpModel()
        _, status, stages = _stable_search.stable_search(cp_model, model, (0, 0, 0, 0), monotonic() - 1)
        self.assertEqual(status, cp_model.UNKNOWN)
        self.assertEqual([s["status"] for s in stages], ["UNKNOWN", "NOT_RUN", "NOT_RUN", "NOT_RUN"])
        self.assertIsNone(stages[0]["objective_value"])

    def test_feasible_stage_with_spare_budget_passes_upper_bound_and_hints(self):
        model = cp_model.CpModel()
        value = model.new_int_var(1, 5, "value")
        real = _stable_search._run_stage
        calls = []

        class Incumbent:
            best_objective_bound = 0

            def __init__(self, solver):
                self.solver = solver

            def __getattr__(self, name):
                return getattr(self.solver, name)

        def early(cp, current, remaining):
            calls.append(len(current.proto.solution_hint.vars))
            if len(calls) == 3:
                # Produce an authentic, deliberately suboptimal incumbent for the third objective.
                search = current.clone()
                search.add(value == 4)
                solver, _ = real(cp, search, remaining)
                return Incumbent(solver), cp.FEASIBLE
            return real(cp, current, remaining)

        with patch.object(_stable_search, "_run_stage", side_effect=early):
            solver, status, stages = _stable_search.stable_search(
                cp_model, model, (0, 0, value, 2 * value), monotonic() + 3)
        self.assertEqual(status, cp_model.FEASIBLE)
        self.assertEqual([s["status"] for s in stages], ["OPTIMAL", "OPTIMAL", "FEASIBLE", "OPTIMAL"])
        self.assertEqual([s["objective_value"] for s in stages], [0, 0, 1, 2])
        self.assertEqual(stages[2]["best_bound"], 0)
        self.assertEqual(solver.value(value), 1)
        self.assertGreater(calls[-1], 0)
