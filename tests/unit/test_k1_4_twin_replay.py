"""Exercise physical marriage clocks without scheduled start hints masking a missing edge."""

from unittest import TestCase

from iuos.app.what_if_api import _plan_rows
from iuos.engine import plan_schedule
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph, stamp
from tests.helpers.marriage_cases import marriage_view, staged_child
from twin_hub.simulation import RunStore


class TwinMarriageClockTests(TestCase):
    def test_flow_station_changes_over_before_processing_and_withdraws_only_at_marriage(self):
        view = marriage_view(FLOW)
        for station in view["resources"]:
            station["initial_setup"] = "old"
        change = dict(duration_s=2, cost=0)
        view["processes"]["sequence_setup"] = {
            stage: {"old": {"standard": change}} for stage in ("battery", "marriage")}
        view["assemblies"][0]["slots"][0]["max_wait_s"] = 0
        plan = plan_schedule(checked_graph(view), objective="makespan", approval_lead_seconds=0)
        self.assertTrue(plan.feasible)
        hints = _plan_rows(plan, view)
        actual = RunStore().create(view, hints)["tracks"]["candidate"]
        expected = {r["unit_id"]: (r["start_s"], r["end_s"]) for r in hints}
        self.assertEqual(expected["battery-01"], (2, 5))
        self.assertEqual(expected["VIN"], (5, 7))
        self.assertEqual({r["unit_id"]: (r["start_s"], r["end_s"]) for r in actual["operations"]}, expected)
        disturbed = RunStore().create(view, hints, {"ad_hoc_unavailable_windows": [
            {"resource_id": "BAT", "starts_at": stamp(view, 4), "ends_at": stamp(view, 8)}]})
        visits = {r["unit_id"]: r for r in disturbed["tracks"]["candidate"]["operations"]}
        self.assertEqual(visits["battery-01"]["end_s"], 9)
        self.assertEqual(visits["VIN"]["start_s"], 9)
        late_setup = RunStore().create(view, hints, {"ad_hoc_unavailable_windows": [
            {"resource_id": "JOIN", "starts_at": stamp(view, 0), "ends_at": stamp(view, 5)}]})
        stalled = late_setup["tracks"]["candidate"]
        self.assertIsNone(next(r["start_s"] for r in stalled["operations"] if r["unit_id"] == "VIN"))
        self.assertTrue(any(v["rule"] == "assembly_kitting" for v in stalled["violations"]))

    def test_consecutive_discrete_child_visits_respect_route_order_and_lag(self):
        view = staged_child(JOB)
        view["materials"] = {"requirements": [], "supplies": []}
        battery = view["processes"]["operations"][1]
        battery.update(predecessor_ids=[], parameters={})

        track = RunStore().create(view, [])["tracks"]["candidate"]
        times = {r["operation_id"]: (r["start_s"], r["end_s"]) for r in track["operations"]}
        self.assertEqual(times["prep"], (0, 2))
        self.assertEqual(times["battery"], (3, 6))
        self.assertEqual(times["marriage"], (7, 9))
        self.assertEqual(track["violations"], [])

    def test_bounded_marriage_uses_the_terminal_childs_minimum_lag(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = marriage_view(model)
                view["processes"]["operations"][0]["min_lag_s"] = 2
                view["assemblies"][0]["slots"][0]["max_wait_s"] = 2
                track = RunStore().create(view, [])["tracks"]["candidate"]
                join = next(r for r in track["operations"] if r["unit_id"] == "VIN")
                self.assertEqual((join["start_s"], join["end_s"]), (5, 7))
                self.assertEqual(track["violations"], [])

    def test_marriage_operation_wait_accepts_routed_children_and_prebuilt_stock(self):
        for model in (JOB, FLOW):
            for stock in (False, True):
                with self.subTest(model=model, stock=stock):
                    view = marriage_view(model)
                    view["processes"]["operations"][-1]["parameters"]["max_wait_s"] = 3
                    if stock:
                        view["units"][0]["route"] = []
                    track = RunStore().create(view, [])["tracks"]["candidate"]
                    join = next(r for r in track["operations"] if r["unit_id"] == "VIN")
                    self.assertEqual(join["start_s"], 2 if stock else 3)
                    self.assertEqual(track["violations"], [])
