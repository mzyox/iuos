"""Independent bounded counterexamples for the K3.1 slot slice."""

import ast
from dataclasses import replace
from pathlib import Path
import sys
from unittest import TestCase

from tests.helpers.slot_oracle import Block, Machine, Placement, Slot, Visit, feasible, solve


def tiny(**changes):
    base = Machine("machine-form", 60, (Slot("A", "type"), Slot("B", "type")),
                   (Visit("form/VIN-02", "VIN-02", "type", 60),
                    Visit("form/matrix-unit-1", "matrix-unit-1", "type", 60)), quota=2)
    return replace(base, **changes)


def on(name, start, end):
    return Placement("machine-form", name, start, end)


class SlotOracleTests(TestCase):
    def test_independence(self):
        body = (Path(__file__).resolve().parents[1]/"helpers/slot_oracle.py").read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(body)):
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn(node.module, {"itertools", "dataclasses"})
            if isinstance(node, ast.Import):
                self.assertTrue(all(a.name in sys.stdlib_module_names and a.name != "importlib" for a in node.names))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, {"__import__", "exec", "eval"})

    def test_raw_two_slot_fixture_and_shared_parent_quota(self):
        p = tiny()
        result = solve(p)
        self.assertEqual(result.objective, (0, 60))
        self.assertEqual({v.slot_id for v in result.assignments.values()}, {"A", "B"})
        self.assertTrue(feasible(p, result.assignments))
        self.assertFalse(feasible(p, {k: on("A", 0, 60) for k in result.assignments}))
        self.assertIsNone(solve(replace(p, quota=1)))
        self.assertEqual(solve(replace(p, quota=None)), result)

    def test_half_open_holds_and_locked_opening_work(self):
        p = tiny(horizon=120, blocks=(Block("held", "A", -4, 120),))
        self.assertEqual(solve(p).objective, (0, 120))
        self.assertIsNone(solve(replace(p, blocks=p.blocks + (Block("also", "B", 0, 120),))))
        self.assertEqual(solve(replace(p, blocks=p.blocks*2)), solve(p))
        v = Visit("locked", "a", "type", 6, lock=on("A", -2, 4))
        q = tiny(horizon=8, visits=(v, Visit("other", "b", "type", 4, allowed=("A",))))
        self.assertEqual(solve(q).assignments["other"], on("A", 4, 8))
        self.assertFalse(feasible(q, {"locked": on("B", -2, 4), "other": on("A", 4, 8)}))
        self.assertIsNone(solve(replace(q, quota=1)))

    def test_per_slot_changeover_cost_prefix_and_bounds(self):
        p = tiny(horizon=5, slots=(Slot("A", "x", prefix=("y",)), Slot("B", "x")),
                 visits=(Visit("a", "a", "x", 2), Visit("b", "b", "y", 2)),
                 changes={("y", "x"): (2, 7), ("x", "y"): (1, 2)})
        result = solve(p)
        self.assertEqual(result.objective, (0, 2))
        self.assertEqual(result.assignments["a"].slot_id, "B")
        self.assertFalse(feasible(p, {"a": on("A", 0, 2), "b": on("B", 0, 2)}))
        self.assertTrue(feasible(p, {"a": on("A", 2, 4), "b": on("B", 1, 3)}))
        self.assertIsNone(solve(replace(p, minimum=2)))
        # With five seconds both visits can run on B, paying only x -> y.
        self.assertEqual(solve(replace(p, maximum=1)).objective, (2, 5))
        self.assertEqual(solve(replace(p, maximum=1, horizon=4)).objective, (9, 4))

    def test_parent_and_local_windows_block_setup_as_well_as_processing(self):
        p = tiny(horizon=6, visits=(Visit("a", "a", "x", 2),), changes={("type", "x"): (2, 4)},
                 blocks=(Block("local", "A", 0, 3), Block("all", None, 0, 2)))
        self.assertEqual(solve(p).assignments["a"], on("B", 4, 6))
        self.assertIsNone(solve(replace(p, horizon=5)))
        self.assertFalse(feasible(p, {"a": on("B", 2, 4)}))

    def test_global_window_orders_by_start_then_unit_not_completion_or_input(self):
        p = tiny(horizon=6, quota=None, slots=(Slot("A", "type"), Slot("B", "type"), Slot("C", "type")),
                 visits=(Visit("y", "b", "type", 5, options=("extra",)),
                         Visit("x", "a", "type", 1, options=("extra",)),
                         Visit("z", "c", "type", 2)), caps=(("extra", 2, 1),))
        bad = {"x": on("A", 0, 1), "y": on("B", 0, 5), "z": on("C", 0, 2)}
        self.assertFalse(feasible(p, bad))
        self.assertTrue(feasible(p, dict(bad, y=on("B", 1, 6))))
        self.assertEqual(solve(p), solve(replace(p, visits=p.visits[::-1], slots=p.slots[::-1])))

    def test_previous_quota_and_same_family_minimum_cannot_be_pooled(self):
        p = tiny(horizon=2, visits=(Visit("v1", "a", "type", 2), Visit("v2", "b", "type", 2)))
        self.assertIsNone(solve(replace(p, used=1)))
        self.assertIsNone(solve(replace(p, minimum=2)))
        self.assertEqual(solve(replace(p, minimum=2, horizon=4)).objective, (0, 4))

    def test_malformed_and_unsupported_inputs_fail_closed(self):
        p = tiny()
        for q in (replace(p, slots=p.slots*2), replace(p, visits=p.visits*2),
                  replace(p, blocks=(Block("ambiguous", "missing", 0, 2),)),
                  replace(p, shared_setup=True), replace(p, quota=True)):
            with self.assertRaises(ValueError):
                solve(q)
        self.assertFalse(feasible(p, {}))
