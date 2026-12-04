"""Forward simulation binds the candidate's selected lots to physical start or completion events."""

from copy import deepcopy
from unittest import TestCase

from tests.contract.test_twin_simulation import example, operation, stamp, view_for
from twin_hub.simulation import RunStore
from twin_hub.simulation.lot_claims import validate_claims


def cut_for(when, arrival):
    cut = view_for("discrete_job_shop")
    cut["materials"] = example("assembly")["materials"]
    need, = cut["materials"]["requirements"]
    need.update(order_id="ORDER-A", operation_id="form", consume_at=when)
    lot, = cut["materials"]["supplies"]
    lot.update(available_s=arrival, available_at=stamp(cut, arrival))
    return cut, need, lot


class TwinMaterialTests(TestCase):
    def test_start_and_end_issue_occurs_at_its_own_physical_event(self):
        for when, start, end in (("start", 40, 100), ("end", 0, 60)):
            with self.subTest(when=when):
                cut, _, _ = cut_for(when, 40)
                run = RunStore().create(cut, [])
                for track in ("candidate", "baseline"):
                    step = operation(run, track, "VIN-02", "form")
                    self.assertEqual((step["start_s"], step["end_s"]), (start, end))
                    claim, = run["tracks"][track]["material_lot_allocations"]
                    self.assertEqual((claim["consume_at"], claim["consume_s"]), (when, start if when == "start" else end))

    def test_unavailable_end_material_prevents_premature_completion(self):
        cut, _, _ = cut_for("end", 1200)
        run = RunStore().create(cut, [], dict(horizon_s=610))
        step = operation(run, "candidate", "VIN-02", "form")
        self.assertEqual(step["end_s"], 1200)
        self.assertEqual(run["tracks"]["candidate"]["unmet_materials"][0]["shortage_quantity"], 1)
        claim, = run["tracks"]["candidate"]["material_lot_allocations"]
        self.assertEqual(claim["consume_s"], 1200)

    def test_candidate_reservations_use_named_lot_and_reject_a_forged_consumption(self):
        cut, need, lot = cut_for("end", 30)
        alternative = dict(lot, supply_id="fast", warehouse_id="spare", available_at=stamp(cut, 0), available_s=0)
        cut["materials"]["supplies"].append(alternative)
        need["allowed_warehouse_ids"].append("spare")
        step = dict(order_id="ORDER-A", operation_id="form", unit_id="VIN-02", start_s=0, end_s=60)
        claim = dict(demand_id=need["demand_id"], supply_id=lot["supply_id"], order_id="ORDER-A", unit_id="VIN-02",
                     item_id=lot["item_id"], warehouse_id=lot["warehouse_id"], allocated_quantity=1,
                     operation_id="form", consume_at="end", consume_s=60)
        run = RunStore().create(cut, [step], material_lot_allocations=[claim])
        actual, = run["tracks"]["candidate"]["material_lot_allocations"]
        self.assertEqual(actual, claim)
        for changes in ({"allocated_quantity": 2}, {"warehouse_id": "spare"}, {"consume_s": 59},
                        {"supply_id": "nonexistent"}, {"consume_at": "start"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                RunStore().create(cut, [step], material_lot_allocations=[dict(claim, **changes)])
        for rows in ([], [claim, deepcopy(claim)]):
            with self.assertRaises(ValueError):
                RunStore().create(cut, [step], material_lot_allocations=rows)

    def test_ten_minute_claim_cannot_take_a_twenty_minute_receipt(self):
        cut, req, lot = cut_for("start", 1200)
        req.update(quantity=5, gross_quantity=5)
        lot.update(on_hand=0, incoming_quantity=10, available=10)
        op = dict(order_id="ORDER-A", operation_id="form", unit_id="VIN-02", start_s=600, end_s=660)
        claim = dict(demand_id=req["demand_id"], supply_id=lot["supply_id"], item_id=lot["item_id"],
                     warehouse_id=lot["warehouse_id"], order_id="ORDER-A", operation_id="form", unit_id="VIN-02",
                     consume_at="start", consume_s=600, allocated_quantity=5)
        with self.assertRaisesRegex(ValueError, "consumption instant"):
            RunStore().create(cut, [op], material_lot_allocations=[claim])
        run = RunStore().create(cut, [op])
        self.assertEqual(operation(run, "candidate", "VIN-02", "form")["start_s"], 1200)

    def test_scoped_candidate_accounts_for_external_mes_consumption_in_same_lot(self):
        cut, need, lot = cut_for("end", 0)
        second_unit = dict(cut["units"][0], order_id="other", unit_id="outside")
        cut["units"].append(second_unit)
        cut["orders"].append(dict(cut["orders"][0], order_id="other"))
        cut["materials"]["requirements"].append(dict(need, demand_id="external", order_id="other"))
        cut["executions"] = [dict(order_id="other", operation_id="form", unit_id="outside",
                                  state="running", starts_at=stamp(cut, 0), ends_at=stamp(cut, 60),
                                  actual_starts_at=stamp(cut, 5))]
        lot.update(on_hand=2, available=2)
        inside = dict(order_id="ORDER-A", operation_id="form", start_s=0, end_s=60, unit_id="VIN-02")
        claim = dict(demand_id=need["demand_id"], supply_id=lot["supply_id"], item_id=lot["item_id"],
                     warehouse_id=lot["warehouse_id"], order_id="ORDER-A", operation_id="form", unit_id="VIN-02",
                     consume_at="end", consume_s=60, allocated_quantity=1)
        external = dict(claim, demand_id="external", order_id="other", unit_id="outside", consume_s=65)
        held = validate_claims(cut, [inside], [claim, external], as_of=stamp(cut, 20))
        self.assertEqual(held["external", "other", "outside"], {lot["supply_id"]: 1})
        with self.assertRaisesRegex(ValueError, "consumption instant"):
            validate_claims(cut, [inside], [claim, dict(external, consume_s=60)], as_of=stamp(cut, 20))
