"""The frozen twin accounts for every reported station and buffer occupant."""

from unittest import TestCase

from tests.fakes.coverage_cases import FLOW, cut, stamp
from twin_hub.simulation.engine import simulate_track


def placed(v, kind, ref, **bindings):
    v["units"][0]["current_position"] = dict(kind=kind, ref_id=ref, **bindings)
    return v["units"][0]["unit_id"]


class TwinPositionTests(TestCase):
    def test_downstream_flow_visit_requires_its_physical_stage_and_declared_role(self):
        for bound in (False, True):
            v = cut(FLOW, 1)
            unit = v["units"][0]
            if bound:
                unit["operation_instances"] = [dict(operation_id=op, operation_instance_id=f"visit-{i}")
                                               for i, op in enumerate(unit["route"])]
            v["processes"]["operations"][1]["required_roles"] = ["form"]
            with self.subTest(bound=bound):
                blocked = simulate_track(v, [], {})
                finish = next(r for r in blocked["operations"] if r["operation_id"] == "finish")
                self.assertIsNone(finish["start_s"])
                v["resources"][1]["groups"] = ["form"]
                qualified = simulate_track(v, [], {})
                finish = next(r for r in qualified["operations"] if r["operation_id"] == "finish")
                self.assertEqual(finish["resource_ids"], ["machine-finish"])
                self.assertIsNotNone(finish["end_s"])

    def test_station_position_requires_a_bound_occupied_station(self):
        v = cut(FLOW, 1)
        uid = placed(v, "station", "machine-form")
        with self.assertRaisesRegex(ValueError, f"unmapped_unit_position.*{uid}.*machine-form"):
            simulate_track(v, [], {})
        v["executions"] = [dict(order_id="ORDER-A", unit_id=uid, operation_id="form",
                                resource_id="machine-form", actual_starts_at=stamp(v, 0), state="running")]
        track = simulate_track(v, [], {})
        self.assertTrue(next(op for op in track["operations"] if op["operation_id"] == "form")["locked"])
        placed(v, "station", "machine-finish")
        with self.assertRaisesRegex(ValueError, "unmapped_unit_position.*machine-finish"):
            simulate_track(v, [], {})

    def test_buffer_position_requires_matching_physical_inventory(self):
        v = cut(FLOW, 1)
        uid = placed(v, "buffer", "queue")
        with self.assertRaisesRegex(ValueError, "unmapped_unit_position.*queue"):
            simulate_track(v, [], {})
        zone = v["buffers"][0]
        lane = zone["lanes"][0]
        lane["units"] = [dict(unit_id=uid, position_index=0, entered_at=stamp(v, 0))]
        zone.update(initial_occupancy=1, occupants=[uid])
        v["units"][0]["route"] = ["finish"]
        placed(v, "buffer", "queue", lane_id=lane["lane_id"], position_index=0)
        self.assertTrue(simulate_track(v, [], {})["operations"])
        for wrong in (dict(lane_id="unbound"), dict(position_index=1)):
            placed(v, "buffer", "queue", **wrong)
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, "unmapped_unit_position.*queue"):
                simulate_track(v, [], {})

    def test_held_and_repair_units_reserve_their_declared_station(self):
        for status in ("hold", "repair"):
            v = cut(FLOW, 2)
            placed(v, "station", "machine-form")
            v["units"][0]["status"] = status
            with self.subTest(status=status):
                track = simulate_track(v, [], {})
                self.assertTrue(any(span["resource_id"] == "machine-form" and span["state"] == "held"
                                    for span in track["reservations"]))
