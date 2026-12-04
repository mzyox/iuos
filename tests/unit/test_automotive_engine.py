"""Verify the automotive solver and its independent schedule checks."""

from copy import deepcopy
from json import loads
from pathlib import Path
from unittest import TestCase


SCENE = Path(__file__).resolve().parents[2] / "deploy/scenarios/automotive_shift.json"


class AutomotiveEngineTests(TestCase):
    def setUp(self):
        self.scene = loads(SCENE.read_text(encoding="utf-8"))
        self.scene["vehicles"] = self.scene["vehicles"][:8]
        vehicles = self.scene["vehicles"]
        self.scene["orders"] = [
            {**order, "quantity": sum(vehicle["order"] == order["id"] for vehicle in vehicles)}
            for order in self.scene["orders"][:2]
        ]

    def test_cross_shop_plan_verifies_and_tampering_is_detected(self):
        from iuos.engine._flow_rules import verify_flow_rules
        from iuos.engine.solver import solve_flow_schedule

        fastest = solve_flow_schedule(self.scene, objective="makespan")
        cheapest = solve_flow_schedule(self.scene)
        for plan in (fastest, cheapest):
            with self.subTest(goal=plan["goal"]):
                self.assertEqual(plan["status"], "OPTIMAL")
                report = verify_flow_rules(self.scene, plan)
                self.assertTrue(report["ok"], report["violations"])
                self.assertEqual(report["total_cost"], plan["total_cost"])
                self.assertEqual(report["makespan_s"], plan["makespan_s"])
                self.assertEqual(report["buffers"]["WP"]["opening_inventory"], 2)
                self.assertEqual(report["buffers"]["PA"]["opening_inventory"], 2)
        self.assertLessEqual(cheapest["total_cost"], fastest["total_cost"])
        self.assertLessEqual(fastest["makespan_s"], cheapest["makespan_s"])

        tampered = deepcopy(cheapest)
        tampered["stages"]["P"][0]["start_s"] -= 1
        tampered["total_cost"] += 1
        report = verify_flow_rules(self.scene, tampered)
        self.assertFalse(report["ok"])
        self.assertTrue(any("processing duration" in violation for violation in report["violations"]))
        self.assertTrue(any("reported total cost" in violation for violation in report["violations"]))

    def test_infeasible_horizon_returns_no_schedule_or_outcome_metrics(self):
        from iuos.engine.solver import solve_flow_schedule

        plan = solve_flow_schedule(self.scene, horizon_min=1)
        self.assertEqual(plan["status"], "INFEASIBLE")
        self.assertEqual(plan["horizon_s"], 60)
        self.assertEqual(plan["stages"], {})
        self.assertIsNone(plan["makespan_s"])
        self.assertIsNone(plan["total_cost"])

    def test_negative_transfer_is_rejected_by_solver_and_verifier(self):
        from iuos.engine._flow_rules import verify_flow_rules
        from iuos.engine.solver import solve_flow_schedule

        plan = solve_flow_schedule(self.scene)
        self.assertTrue(verify_flow_rules(self.scene, plan)["ok"])
        for pair in ("WP", "PA"):
            with self.subTest(pair=pair):
                scene = {**self.scene, "transport_s": {**self.scene["transport_s"], pair: -1}}
                report = verify_flow_rules(scene, plan)
                self.assertFalse(report["ok"])
                self.assertTrue(any(f"transport_s.{pair}" in error for error in report["violations"]))
                with self.assertRaisesRegex(ValueError, rf"transport_s\.{pair}"):
                    solve_flow_schedule(scene)

    def test_verifier_detects_processing_before_predecessor_finishes(self):
        from iuos.engine._flow_rules import verify_flow_rules
        from iuos.engine.solver import solve_flow_schedule

        plan = solve_flow_schedule(self.scene)
        weld = plan["stages"]["W1"][0]
        painting = next(row for row in plan["stages"]["P"] if row["unit"] == weld["unit"])
        painting["start_s"] = weld["end_s"] - 1
        report = verify_flow_rules(self.scene, plan)
        self.assertFalse(report["ok"])
        self.assertIn(f"WP/{weld['unit']} starts P before W finishes", report["violations"])
