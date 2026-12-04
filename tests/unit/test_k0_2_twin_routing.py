"""The twin indexes work by order and instance while tracking physical unit locations."""

from datetime import datetime, timedelta
from unittest import TestCase

from tests.fakes.k0_2_snapshots import repeated_inspection, twice_through_flow
from twin_hub.simulation.engine import Track, simulate_track
from twin_hub.simulation.visits import prepare_visits


class TwinRoutingTests(TestCase):
    def test_duplicate_instance_is_rejected_within_an_order_and_allowed_across_orders(self):
        view = twice_through_flow()
        for unit in view["units"]:
            unit["operation_instances"] = [dict(operation_id=stage, operation_instance_id=stage)
                                           for stage in unit["route"]]
        with self.assertRaisesRegex(ValueError, "Duplicate operation instance in order"):
            simulate_track(view, [], {})
        first = view["orders"][0]
        first["quantity"] = 1
        second = {**first, "order_id": "another-order"}
        view["orders"].append(second)
        view["units"][1]["order_id"] = second["order_id"]
        frozen, rows, _ = prepare_visits(view, [])
        track = Track(frozen, rows, {})
        self.assertEqual(set(track.tasks), {(u["order_id"], op) for u in view["units"] for op in u["route"]})
        self.assertEqual(set(track.pending), set(track.tasks))
        report = simulate_track(view, [], {})
        self.assertTrue(all(op["end_s"] is not None for op in report["operations"]))

    def test_completed_visit_keeps_its_historical_version(self):
        view = repeated_inspection()
        unit = view["units"][0]
        first = unit["operation_instances"][0]
        now = datetime.fromisoformat(view["as_of"])
        view["executions"] = [dict(first, state="completed", completed_quantity=1, route_version="as-built",
                                   order_id=unit["order_id"], unit_id=unit["unit_id"], execution_id="actual",
                                   resource_id=view["resources"][0]["resource_id"], actual_ends_at=now.isoformat(),
                                   actual_starts_at=(now - timedelta(seconds=10)).isoformat())]
        report = simulate_track(view, [], {})
        actual, *future = report["operations"]
        self.assertTrue(actual["locked"])
        self.assertEqual((actual["operation_instance_id"], actual["route_version"]),
                         (first["operation_instance_id"], "as-built"))
        self.assertTrue(all(row["route_version"] == unit["route_version"] for row in future))
