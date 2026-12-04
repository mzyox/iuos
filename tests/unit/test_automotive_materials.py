"""Exercise assembly material availability in planning, verification, and diagnosis."""

from copy import deepcopy
from json import loads
from pathlib import Path
from unittest import TestCase

from iuos.engine._flow_material import diagnose_material_shortages
from iuos.engine._flow_rules import verify_flow_rules
from iuos.engine.solver import solve_flow_schedule


SCENE = Path(__file__).resolve().parents[2] / "deploy/scenarios/automotive_shift.json"


def _scene_with_arrival(available_at, available_s):
    scene = loads(SCENE.read_text(encoding="utf-8"))
    scene["materials"]["supplies"][1].update(available_at=available_at, available_s=available_s)
    return scene


class AutomotiveMaterialTests(TestCase):
    def test_early_arrival_preserves_fastest_completion(self):
        scene = _scene_with_arrival("08:10:00", 600)
        plan = solve_flow_schedule(scene, objective="makespan")

        self.assertEqual(plan["status"], "OPTIMAL")
        self.assertEqual(plan["makespan_s"], 2985)
        report = verify_flow_rules(scene, plan)
        self.assertTrue(report["ok"], report["violations"])
        balance = report["materials"]["PACK-STD"]
        self.assertEqual(balance["closing_balance"], 0)
        self.assertGreaterEqual(balance["min_balance"], 0)

    def test_delayed_arrival_reserves_opening_stock_for_first_order(self):
        scene = _scene_with_arrival("08:41:00", 2460)
        plan = solve_flow_schedule(scene, objective="makespan")

        self.assertEqual(plan["status"], "OPTIMAL")
        self.assertEqual(plan["makespan_s"], 3455)
        starts = {row["unit"]: row["start_s"] for row in plan["stages"]["A"]}
        for vehicle in ("V02", "V03"):
            self.assertLess(starts[vehicle], 2460)
        for vehicle in ("V07", "V11", "V15"):
            self.assertGreaterEqual(starts[vehicle], 2460)
        report = verify_flow_rules(scene, plan)
        self.assertTrue(report["ok"], report["violations"])
        self.assertEqual(len(report["orders"]), 4)
        self.assertTrue(all(order["slack_s"] >= 0 for order in report["orders"]))

        tampered = deepcopy(plan)
        vehicle = next(row for row in tampered["stages"]["A"] if row["unit"] == "V07")
        vehicle["start_s"] = 2459
        tampered_report = verify_flow_rules(scene, tampered)
        self.assertFalse(tampered_report["ok"])
        self.assertIn("material PACK-STD shortage at 2459s for V07: balance -1", tampered_report["violations"])

    def test_late_arrival_prevents_meeting_first_two_order_deadlines(self):
        scene = _scene_with_arrival("08:51:00", 3060)
        plan = solve_flow_schedule(scene, objective="makespan")
        self.assertEqual(plan["status"], "INFEASIBLE")

        self.assertEqual(diagnose_material_shortages(scene, plan["horizon_s"]), [{
            "item": "PACK-STD", "orders": ["SO-01", "SO-02"], "units": ["V02", "V03", "V07"],
            "deadline_s": 3000, "latest_consume_s": 2850, "required_qty": 3,
            "available_qty": 2, "shortage_qty": 1,
            "next_supply": {"id": "MAT-ASN-01", "available_at": "08:51:00", "available_s": 3060,
                            "quantity": 3, "source_doc": "ASN-PACK-01"},
        }])

    def test_diagnostic_reports_strongest_cutoff_and_the_receipt_that_misses_it(self):
        scene = _scene_with_arrival("08:45:50", 2750)
        scene["orders"] = [{"id": "O", "due_s": 3000, "quantity": 4}]
        scene["vehicles"] = [
            {"id": f"car-{index}", "order": "O", "options": ["battery"]} for index in range(4)
        ]
        receipt = scene["materials"]["supplies"].pop(1)
        scene["materials"]["supplies"] = [receipt]

        self.assertEqual(diagnose_material_shortages(scene), [{
            "item": "PACK-STD", "orders": ["O"], "units": ["car-0", "car-1", "car-2", "car-3"],
            "deadline_s": 3000, "latest_consume_s": 2700, "required_qty": 3,
            "available_qty": 0, "shortage_qty": 3,
            "next_supply": {"id": "MAT-ASN-01", "available_at": "08:45:50", "available_s": 2750,
                            "quantity": 3, "source_doc": "ASN-PACK-01"},
        }])

        receipt["quantity"] = 1
        shortage, = diagnose_material_shortages(scene)
        self.assertEqual((shortage["latest_consume_s"], shortage["shortage_qty"]), (2850, 3))
        self.assertIsNone(shortage["next_supply"])

    def test_diagnostic_selects_one_evidence_record_per_material_across_deadlines(self):
        scene = _scene_with_arrival("08:49:10", 2950)
        scene["orders"] = [
            {"id": "first", "due_s": 3000, "quantity": 1},
            {"id": "second", "due_s": 3150, "quantity": 1},
        ]
        scene["vehicles"] = [
            {"id": order, "order": order, "options": ["battery"]} for order in ("first", "second")
        ]
        receipt = scene["materials"]["supplies"][1]
        scene["materials"]["supplies"] = [receipt]

        for quantity, orders, cutoff, deficit in (
            (3, ["first"], 2850, 1),
            (1, ["first", "second"], 3000, 1),
            (0, ["first", "second"], 3000, 2),
        ):
            with self.subTest(quantity=quantity):
                receipt["quantity"] = quantity
                scene["materials"]["supplies"] = [receipt] if quantity else []
                summaries = [(row["orders"], row["latest_consume_s"], row["shortage_qty"])
                             for row in diagnose_material_shortages(scene)]
                self.assertEqual(summaries, [(orders, cutoff, deficit)])

    def test_assembly_can_use_a_delivery_in_the_same_second(self):
        scene = _scene_with_arrival("08:41:00", 2460)
        vehicle = next(vehicle for vehicle in scene["vehicles"] if vehicle["id"] == "V07")
        scene["vehicles"] = [{**vehicle, "initial": "painted"}]
        scene["orders"] = [{"id": vehicle["order"], "quantity": 1, "due_s": 3000}]
        scene["materials"]["supplies"] = [{**scene["materials"]["supplies"][1], "quantity": 1}]
        plan = solve_flow_schedule(scene, objective="makespan")

        self.assertEqual(plan["status"], "OPTIMAL")
        self.assertEqual(plan["stages"]["A"][0]["start_s"], 2460)
        report = verify_flow_rules(scene, plan)
        self.assertTrue(report["ok"], report["violations"])
        ledger = report["materials"]["PACK-STD"]
        self.assertEqual([(event["time_s"], event["balance"]) for event in ledger["events"]],
                         [(2460, 1), (2460, 0)])

        truncated = solve_flow_schedule(scene, objective="makespan", horizon_min=40)
        self.assertEqual(truncated["status"], "INFEASIBLE")
        shortage, = diagnose_material_shortages(scene, truncated["horizon_s"])
        self.assertEqual((shortage["deadline_s"], shortage["available_qty"], shortage["shortage_qty"]), (2400, 0, 1))
        self.assertEqual(shortage["next_supply"]["available_s"], 2460)

    def test_planner_and_verifier_share_shift_calendar_receipt_offsets(self):
        for clock, offset in (("07:50:00", 0), ("08:41:00.000001", 2461)):
            with self.subTest(clock=clock):
                scene = _scene_with_arrival(clock, offset)
                vehicle = next(vehicle for vehicle in scene["vehicles"] if vehicle["id"] == "V07")
                scene["vehicles"] = [{**vehicle, "initial": "painted"}]
                scene["orders"] = [{"id": vehicle["order"], "quantity": 1, "due_s": 3000}]
                scene["materials"]["supplies"] = [{**scene["materials"]["supplies"][1], "quantity": 1}]

                plan = solve_flow_schedule(scene, objective="makespan")
                self.assertEqual(plan["status"], "OPTIMAL")
                report = verify_flow_rules(scene, plan)
                self.assertTrue(report["ok"], report["violations"])
                ledger = report["materials"]["PACK-STD"]
                self.assertEqual(ledger["events"][0]["time_s"], offset)
                self.assertEqual(ledger["opening_balance"], int(offset == 0))
                self.assertGreaterEqual(plan["stages"]["A"][0]["start_s"], offset)

    def test_diagnostic_uses_smallest_vehicle_demand_for_earliest_required_slot(self):
        scene = _scene_with_arrival("08:02:30", 150)
        scene["orders"] = [{"id": "O", "due_s": 300, "quantity": 2}]
        scene["vehicles"] = [
            {"id": "high", "order": "O", "options": ["battery", "extra"]},
            {"id": "low", "order": "O", "options": ["battery"]},
        ]
        requirements = scene["materials"]["requirements"]
        requirements.append({**requirements[0], "option": "extra", "quantity": 3})
        supplies = scene["materials"]["supplies"]
        supplies[0]["quantity"] = 1
        supplies[1]["quantity"] = 4

        self.assertEqual(diagnose_material_shortages(scene), [])
        supplies.pop(0)
        supplies[0]["quantity"] = 5
        shortage, = diagnose_material_shortages(scene)
        self.assertEqual((shortage["latest_consume_s"], shortage["required_qty"], shortage["available_qty"]), (0, 1, 0))
        self.assertEqual(shortage["units"], ["high", "low"])

    def test_invalid_material_rows_are_rejected_even_for_a_short_horizon(self):
        scene = _scene_with_arrival("08:51:00", 3060)
        invalid_fields = (
            ("requirements", "quantity", True), ("requirements", "stage", "P"),
            ("requirements", "consume_at", "middle"), ("supplies", "available_s", -1),
            ("supplies", "available_s", 3060.0), ("supplies", "available_s", 3059),
            ("supplies", "available_at", "8:51:00"), ("supplies", "source_doc", " "),
        )
        for table, field, value in invalid_fields:
            with self.subTest(table=table, field=field):
                invalid = deepcopy(scene)
                invalid["materials"][table][-1][field] = value
                with self.assertRaisesRegex(ValueError, field):
                    solve_flow_schedule(invalid, horizon_min=1)
