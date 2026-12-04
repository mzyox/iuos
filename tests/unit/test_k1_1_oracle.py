"""Independent reference checks for the bounded integer scheduling oracle."""

import ast
from dataclasses import replace
from pathlib import Path
import sys
from unittest import TestCase

from tests.helpers.exhaustive_oracle import Problem, Slot, Station, Task, Transfer, feasible, solve


class ExhaustiveOracleTests(TestCase):
    def test_oracle_dependencies_are_exclusively_static_standard_library_imports(self):
        tests = Path(__file__).resolve().parents[1]
        helpers = tests / "helpers"
        for path in (tests / "__init__.py", helpers / "__init__.py", helpers / "oracle_model.py",
                     helpers / "exhaustive_oracle.py"):
            with self.subTest(path=path.name):
                self._check_imports(path)

    def _check_imports(self, path):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                if path.name == "exhaustive_oracle.py" and node.module == "tests.helpers.oracle_model":
                    self.assertEqual({alias.name for alias in node.names},
                                     {"Station", "Task", "Unit", "Transfer", "Slot", "MaterialNeed",
                                      "StockLot", "Problem", "Result"})
                    continue  # The model and both package initializers are checked above.
                names = [node.module]
            else:
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    self.assertNotIn(node.func.id, {"__import__", "eval", "exec"})
                if isinstance(node, ast.Attribute):
                    self.assertNotIn(node.attr, {"__import__", "eval", "exec", "import_module"})
                continue
            for name in names:
                root = name.split(".")[0]
                self.assertIn(root, sys.stdlib_module_names)
                self.assertNotIn(root, {"importlib", "iuos", "ortools", "z3"})

    def test_capacity_blackout_half_open_buffer_and_extension_predicate(self):
        tasks = tuple(Task(job + stage, job, 1, (stage,)) for job in "abc" for stage in "xy")
        transfers = tuple(Transfer(job + "x", job + "y", 1, 3, "queue") for job in "abc")
        problem = Problem(tasks, transfers, {"x": Station(2, ((0, 1),)), "y": Station(2)},
                          9, buffers={"queue": 1}, deadlines={"a": 3}, weights={"a": 2})
        result = solve(problem)
        self.assertEqual((result.tardiness, result.makespan), (2, 6))
        self.assertTrue(feasible(problem, result.schedule))
        self.assertFalse(feasible(problem, {**result.schedule, "ay": Slot("y", 0, 1)}))
        broad = replace(problem, buffers={"queue": 3})
        self.assertEqual(solve(broad).makespan, 5)
        banned = replace(problem, checks=(lambda schedule: schedule["ax"].start >= 2,))
        self.assertEqual(solve(banned).tardiness, 4)

    def test_parallel_station_choice_and_impossible_lag(self):
        tasks = (Task("a", "a", 1, ("blocked", "free")), Task("b", "a", 1, ("free",)))
        problem = Problem(tasks, (Transfer("a", "b", 1, 1),),
                          {"blocked": Station(1, ((0, 5),)), "free": Station()}, 4)
        result = solve(problem)
        self.assertEqual(result.makespan, 3)
        self.assertEqual(result.schedule["a"].station, "free")
        self.assertIsNone(solve(replace(problem, transfers=(Transfer("a", "b", 2, 1),))))

    def test_five_jobs_cross_three_stations_with_hard_exact_deadlines(self):
        tasks = tuple(Task(job + stage, job, 1, (stage,)) for job in "abcde" for stage in "xyz")
        arcs = tuple(Transfer(job + left, job + right, 0, 0)
                     for job in "abcde" for left, right in (("x", "y"), ("y", "z")))
        problem = Problem(tasks, arcs, {s: Station() for s in "xyz"}, 7,
                          deadlines={job: 3 + i for i, job in enumerate("abcde")}, hard_deadlines=True)
        optimum = solve(problem)
        self.assertEqual((optimum.tardiness, optimum.makespan), (0, 7))
        self.assertTrue(feasible(problem, optimum.schedule))
        self.assertIsNone(solve(replace(problem, horizon=6)))
