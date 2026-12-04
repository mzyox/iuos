"""Bind confirmed station evidence to its unique primary discrete unit on the wire."""
from unittest import TestCase

from southbound_bridge.positions import physical_view
from tests.fakes.k0_snapshots import schedulable_view
from twin_hub.projection.mirror import snapshot_state


class ConfirmedMesExecution(TestCase):
    def view(self, state="running", extra=False, actual=True):
        view = schedulable_view("discrete_job_shop")
        unit = view["units"][0]
        if extra:
            view["units"].append(dict(unit, unit_id="second"))
        row = dict(execution_id="native-job", order_id=unit["order_id"], operation_id=unit["route"][0],
                   resource_id="machine-form", state=state)
        if actual:
            row["actual_starts_at"] = view["plant"]["shift_start"]
        view["executions"] = [row]
        physical_view(view, {})
        return snapshot_state(view)

    def test_unique_primary_unit_is_bound_on_both_execution_and_confirmed_station(self):
        live = self.view()
        unit, = live["units"]
        row, = live["executions"]
        self.assertEqual((row.get("unit_id"), row["resource_id"]), (unit["unit_id"], unit["current_position"]["ref_id"]))
        self.assertEqual(unit["evidence_kind"], "confirmed")

    def test_plans_ambiguous_or_unstarted_records_cannot_confirm_a_station(self):
        for args in ({"state": "scheduled"}, {"extra": True}, {"actual": False}):
            with self.subTest(args=args):
                live = self.view(**args)
                self.assertNotIn("unit_id", live["executions"][0])
                self.assertFalse(any(u["evidence_kind"] == "confirmed" for u in live["units"]))
