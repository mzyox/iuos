"""Check actual local improvements, global incumbent carry, and stale baseline hint filtering."""

from unittest import TestCase

from iuos.engine import plan_schedule, verify_plan
from iuos.engine._lns_search import refine
from iuos.engine._rolling_search import SearchFrame, SearchOptions, keep_incumbent
from iuos.engine.solver import cp_model
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph, parallel
from tests.unit.test_k2_1_freeze_window import cell, close, schedule


def witness(model, fixed):
    local = model.clone()
    for variable, value in fixed:
        local.add(variable == value)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    assert solver.solve(local) == cp_model.OPTIMAL
    return solver


class RollingSearchEdgeTests(TestCase):
    def test_local_improvement_changes_only_the_relaxed_starts(self):
        model = cp_model.CpModel()
        keys = [("order", str(i)) for i in range(5)]
        starts = {key: model.new_int_var(0, 8, key[1]) for key in keys}
        frame = SearchFrame(SearchOptions({}, False, True, 17, 2), model,
                            {key: (var, {"station": 1}) for key, var in starts.items()})
        original = str(model.proto)
        initial = witness(model, [(var, 8) for var in starts.values()])
        goals = (0, 0, 0, sum(starts.values()))
        improved = refine(cp_model, model, frame, goals, initial, True, 2)
        self.assertLess(improved.value(goals[-1]), initial.value(goals[-1]))
        events = frame.options.neighborhoods
        self.assertTrue(any(event["accepted"] for event in events))
        untouched = set(keys).difference(*(event["free_instances"] for event in events))
        self.assertTrue(untouched)
        self.assertTrue(all(improved.value(starts[k]) == 8 for k in untouched))
        self.assertEqual(str(model.proto), original)

    def test_weaker_later_global_witness_cannot_displace_the_better_prefix(self):
        model = cp_model.CpModel()
        first = model.new_bool_var("reassigned")
        second = model.new_int_var(0, 4, "delay")
        model.add(first + second >= 1)
        incumbent = witness(model, ((first, 0), (second, 1)))
        later = witness(model, ((first, 1), (second, 0)))
        kept, status = keep_incumbent(cp_model, incumbent, later, cp_model.OPTIMAL, (first, second), second)
        self.assertIs(kept, incumbent)
        self.assertEqual(status, cp_model.FEASIBLE)

    def test_outage_removes_only_blocked_baseline_visit_from_clock_hints(self):
        for model in (FLOW, JOB):
            with self.subTest(model=model):
                view = cell(model)
                before = schedule(checked_graph(view))
                parallel(view)
                close(view, 0, 0, 8)
                graph = checked_graph(view)
                candidate = plan_schedule(graph, objective="reschedule_stable", baseline_plan=before, use_warm_start=True)
                self.assertEqual(candidate.search_telemetry["hint_counts"]["start"], 1)
                self.assertTrue(verify_plan(candidate, graph, baseline_plan=before).verified)
