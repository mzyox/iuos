"""Slot scheduling checks use independent hand traces and the tiny enumeration oracle."""

from copy import deepcopy
from unittest import TestCase

from tests.fakes.slot_fixture import slot_cut
from tests.helpers.slot_oracle import Machine, Slot, Visit, solve
from twin_hub.simulation.engine import simulate_track
from twin_hub.simulation.equivalence import cut_binding, verify_no_disturbance
from twin_hub.simulation.runs import RunStore


def planned(cut):
    return [dict(u["operation_instances"][0], order_id=u["order_id"], resource_ids=["machine-form"],
                 start_s=0, end_s=60, slot_id=sid, segment_id="line")
            for u, sid in zip(cut["units"], "AB")]


def projection(cut, rows):
    return dict(binding=cut_binding(cut), selected_order_ids=["ORDER-A"], material_lot_allocations=[],
                buffer_events=[], operations=[dict(r, release_s=r["end_s"], locked=False) for r in rows])


class SlotTwinTests(TestCase):
    def test_two_slots_keep_parent_and_visit_identity_and_match_exact_oracle(self):
        cut = slot_cut()
        rows = planned(cut)
        expected = solve(Machine("machine-form", 60, (Slot("A", "type"), Slot("B", "type")),
                                 tuple(Visit(r["operation_instance_id"], r["unit_id"], "type", 60) for r in rows),
                                 quota=2))
        before = deepcopy((cut, rows))
        track = simulate_track(cut, rows[::-1], {})
        for group in ("events", "intervals", "operations"):
            for row in track[group]:
                actual = expected.assignments[row["operation_instance_id"]]
                self.assertEqual((row["slot_id"], row["segment_id"]), (actual.slot_id, "line"))
        self.assertEqual([r["resource_ids"] for r in track["operations"]], [["machine-form"]]*2)
        self.assertTrue(verify_no_disturbance(cut, projection(cut, rows))["passed"])
        self.assertEqual(RunStore().create(cut, rows)["metrics"]["candidate"]["utilization"], 1)
        self.assertEqual((cut, rows), before)

    def test_shared_quota_collision_and_parent_blackout(self):
        cut = slot_cut(quota=1)
        rows = planned(cut)
        track = simulate_track(cut, rows, {})
        self.assertEqual(sum(r["end_s"] is not None for r in track["operations"]), 1)
        self.assertFalse(verify_no_disturbance(cut, projection(cut, rows))["passed"])
        cut = slot_cut()
        rows[1]["slot_id"] = "A"
        self.assertEqual(sorted(r["start_s"] for r in simulate_track(cut, rows, {})["operations"]), [0, 60])
        self.assertFalse(verify_no_disturbance(cut, projection(cut, rows))["passed"])
        outage = dict(resource_id="machine-form", start_s=0, end_s=4)
        track = simulate_track(cut, planned(cut), dict(ad_hoc_unavailable_windows=[outage]))
        self.assertEqual([r["start_s"] for r in track["operations"]], [4, 4])

    def test_advance_setup_and_runs_are_local(self):
        cut = slot_cut()
        cut["topology"]["slots"][0]["initial_setup"] = "previous"
        cut["processes"]["sequence_setup"]["form"]["previous"] = {"type": {"duration_s": 5, "cost": 1}}
        cut["processes"]["run_length_bounds"] = {"machine-form": {"minimum": 2, "maximum": 3}}
        rows = planned(cut)
        rows[0].update(start_s=5, end_s=65)
        track = simulate_track(cut, rows, {})
        self.assertEqual([(e["slot_id"], e["offset_s"]) for e in track["events"]
                          if e["kind"] == "setup_start"], [("A", 0)])
        self.assertEqual({r["slot_id"] for r in track["violations"]}, {"A", "B"})
        self.assertEqual(sorted(r["start_s"] for r in track["operations"]), [0, 5])

    def test_final_cap_is_global_and_sort_is_not_input_order(self):
        cut = slot_cut()
        for u in cut["units"]:
            u["options"] = ["opt"]
        cut["processes"]["sliding_window_caps"] = [dict(option="opt", window=2, limit=1)]
        track = simulate_track(cut, planned(cut)[::-1], {})
        self.assertEqual(track["violations"], [dict(rule="sliding_window_caps", option="opt",
                                                    unit_ids=sorted(u["unit_id"] for u in cut["units"]))])

    def test_ambiguity_and_unsupported_work_cannot_use_parent_only(self):
        cut = slot_cut()
        rows = planned(cut)
        for field, value in (("slot_id", None), ("slot_id", "foreign"), ("segment_id", "wrong"),
                             ("operation_instance_id", "wrong"), ("route_version", "wrong")):
            with self.assertRaises(ValueError):
                simulate_track(cut, [dict(rows[0], **{field:value}), rows[1]], {})
        for change in (dict(executions=[{}]), dict(assemblies=[{}])):
            with self.assertRaises(ValueError):
                simulate_track(dict(cut, **change), rows, {})
        cut["units"][0]["status"] = "hold"
        with self.assertRaises(ValueError):
            simulate_track(cut, rows, {})

    def test_local_outage_pauses_only_that_slot_and_not_twice_under_parent_downtime(self):
        cut = slot_cut()
        slot = cut["topology"]["slots"][0]
        slot["unavailable_windows"] = [["2026-12-03T08:00:01+08:00", "2026-12-03T08:00:05+08:00"]]
        rows = planned(cut)
        trace = simulate_track(cut, rows, {})
        self.assertEqual({r["slot_id"]: r["end_s"] for r in trace["operations"]}, {"A": 64, "B": 60})
        self.assertEqual([r["slot_id"] for r in trace["reservations"] if r["state"] == "interrupted"], ["A"])
        outage = dict(resource_id="machine-form", start_s=2, end_s=4)
        run = RunStore().create(cut, rows, dict(ad_hoc_unavailable_windows=[outage]))
        self.assertEqual(run["metrics"]["candidate"]["utilization"], 1.0)
        self.assertEqual({r["slot_id"]: r["end_s"] for r in run["tracks"]["candidate"]["operations"]},
                         {"A": 64, "B": 62})
