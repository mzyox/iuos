"""Regression traces for cut-time locks, history and physical stage identity."""

from copy import deepcopy
from unittest import TestCase

from tests.fakes.coverage_cases import stamp
from tests.unit.test_k31_twin_slots import planned, projection
from tests.unit.test_slot_progress import hold, progress_cut, report
from twin_hub.simulation.engine import simulate_track
from twin_hub.simulation.equivalence import verify_no_disturbance


class SlotProgressTwinTests(TestCase):
    def test_negative_opening_start_and_locked_slot(self):
        cut = progress_cut()
        report(cut, slot="A", start=-20)
        rows = planned(cut)
        rows[0].update(start_s=-20, end_s=40)
        reference = projection(cut, rows)
        reference["operations"][0]["locked"] = True
        self.assertTrue(verify_no_disturbance(cut, reference)["passed"])
        with self.assertRaises(ValueError):
            simulate_track(cut, [dict(rows[0], slot_id="B"), rows[1]], {})
        cut["executions"][0].pop("slot_id")
        with self.assertRaises(ValueError):
            simulate_track(cut, rows, {})

    def test_hold_counts_once_and_release_restores_the_slot(self):
        cut = progress_cut()
        hold(cut, 0, "A")
        report(cut, slot="A")
        cut["as_of"] = stamp(cut, 10)
        rows = planned(cut)
        track = simulate_track(cut, rows[1:], {})
        self.assertEqual([(r["slot_id"], r["state"]) for r in track["reservations"]], [("A", "held")])
        self.assertEqual(track["operations"][1]["end_s"], 60)
        cut["resources"][0]["shift_quota"] = 1
        self.assertIsNone(simulate_track(cut, rows[1:], {})["operations"][1]["end_s"])
        cut["resources"][0]["shift_quota"] = 2
        cut["units"][0].update(status="normal", current_position=None)
        self.assertEqual(simulate_track(cut, rows, {})["operations"][0]["end_s"], 50)

    def test_hold_blocks_exact_slot_and_rejects_conflicting_actual(self):
        cut = progress_cut()
        hold(cut, 0, "A")
        row = planned(cut)[1]
        track = simulate_track(cut, [dict(row, slot_id="A")], {})
        self.assertIsNone(track["operations"][1]["end_s"])
        self.assertEqual(track["reservations"][0]["slot_id"], "A")
        report(cut, slot="B")
        with self.assertRaises(ValueError):
            simulate_track(cut, [row], {})

    def test_prefix_limits_apply_only_when_extended(self):
        cut = progress_cut()
        report(cut, slot="A", end=24)
        cut["as_of"] = stamp(cut, 24)
        cut["processes"]["run_length_bounds"] = {"machine-form": dict(minimum=1, maximum=1)}
        row = planned(cut)[1]
        same = simulate_track(cut, [dict(row, slot_id="A", start_s=24)], {})
        self.assertEqual(same["operations"][1]["start_s"], 0)
        self.assertEqual([v["slot_id"] for v in same["violations"]], ["A"])
        self.assertFalse(simulate_track(cut, [row], {})["violations"])
        cut["processes"]["run_length_bounds"]["machine-form"]["minimum"] = 2
        self.assertEqual([v["slot_id"] for v in simulate_track(cut, [row], {})["violations"]], ["B"])

    def test_historical_utilization_excludes_local_pause(self):
        cut = progress_cut()
        report(cut, slot="A")
        cut["as_of"] = stamp(cut, 10)
        cut["topology"]["slots"][0]["unavailable_windows"] = [[stamp(cut, 2), stamp(cut, 7)]]
        track = simulate_track(cut, planned(cut)[1:], {})
        self.assertEqual(track["historical_utilization"]["machine-form"], dict(available_s=15, running_s=5))
        self.assertEqual(track["operations"][0]["end_s"], 55)

    def test_duplicate_slot_actual_is_impossible(self):
        cut = progress_cut()
        report(cut, slot="A")
        report(cut, 1, slot="A")
        with self.assertRaises(ValueError):
            simulate_track(cut, [], {})

    def test_multiple_stages_compare_only_final_processing_starts(self):
        cut = progress_cut(220)
        rows = planned(cut)
        cut["resources"].append(dict(deepcopy(cut["resources"][0]), resource_id="finish-line", role="finish"))
        process = cut["processes"]
        process["operations"].append(dict(process["operations"][0], operation_id="finish",
                                          required_roles=["finish"], predecessor_ids=["form"]))
        process["sequence_setup"]["finish"] = process["sequence_setup"]["form"]
        process["sliding_window_caps"] = [dict(option="opt", window=2, limit=1)]
        for u, sid in zip(cut["units"], "XY"):
            u["options"] = ["opt"]
            u["attributes"]["finish"] = "type"
            u["route"].append("finish")
            iid = "finish/" + u["unit_id"]
            visit = dict(u["operation_instances"][0], operation_id="finish", operation_instance_id=iid)
            u["operation_instances"].append(visit)
            cut["topology"]["segments"][0]["operation_instance_ids"].append(iid)
            cut["topology"]["slots"].append(dict(slot_id=sid, initial_setup="type", resource_id="finish-line"))
            rows.append(dict(visit, start_s=60, end_s=120, slot_id=sid, segment_id="line",
                             order_id=u["order_id"], resource_ids=["finish-line"]))
        cut["topology"]["slots"][2]["unavailable_windows"] = [[stamp(cut, 75), stamp(cut, 85)]]
        track = simulate_track(cut, rows[::-1], {})
        self.assertEqual([v["unit_ids"] for v in track["violations"]], [[u["unit_id"] for u in cut["units"]]])
        self.assertEqual({r["slot_id"]: r["end_s"] for r in track["operations"]},
                         dict(A=60, B=60, X=130, Y=120))

    def test_overdue_running_renews_the_approved_duration(self):
        cut = progress_cut(180)
        report(cut, slot="A")
        cut["executions"][0]["ends_at"] = stamp(cut, 17)
        cut["as_of"] = stamp(cut, 20)
        track = simulate_track(cut, planned(cut)[1:], {})
        self.assertEqual(track["operations"][0]["end_s"], 17)

    def test_held_history_reserves_capacity_without_becoming_a_dispatch_row(self):
        cut = progress_cut()
        hold(cut, 0, "A")
        rows = planned(cut)[1:]
        for running in (False, True):
            if running:
                report(cut, slot="A")
            result = verify_no_disturbance(cut, projection(cut, rows))
            self.assertTrue(result["passed"], result)

    def test_local_setup_metadata_and_cost_include_locked_prefix(self):
        cut = progress_cut()
        report(cut, slot="A", end=24)
        cut["as_of"] = stamp(cut, 24)
        cut["units"][0]["attributes"]["form"] = "prev"
        cut["resources"][0]["capabilities"].append("prev")
        matrix = cut["processes"]["sequence_setup"]["form"]
        matrix["type"]["prev"] = dict(duration_s=5, cost=1)
        matrix["prev"] = dict(type=dict(duration_s=6, cost=4))
        row = dict(planned(cut)[1], slot_id="A", start_s=30)
        trace = simulate_track(cut, [row], {})
        self.assertEqual([(r["setup_from"], r["setup_to"], r["setup_s"], r["setup_cost"])
                          for r in trace["operations"]], [("type", "prev", 5, 1), ("prev", "type", 6, 4)])
        self.assertEqual([(e["kind"], e["offset_s"]) for e in trace["events"] if e["kind"] == "setup_start"],
                         [("setup_start", 0)])
        del matrix["prev"]["type"]
        with self.assertRaises(ValueError):
            simulate_track(cut, [row], {})

    def test_unslotted_single_capacity_stage_keeps_legacy_projection(self):
        cut = progress_cut(200)
        rows = planned(cut)
        cut["resources"].append(dict(deepcopy(cut["resources"][0]), resource_id="final", role="finish", capacity=1))
        p = cut["processes"]
        p["operations"].append(dict(p["operations"][0], operation_id="finish", required_roles=["finish"],
                                    predecessor_ids=["form"]))
        p["sequence_setup"]["finish"] = p["sequence_setup"]["form"]
        for index, u in enumerate(cut["units"]):
            iid = "finish/" + u["unit_id"]
            visit = dict(u["operation_instances"][0], operation_id="finish", operation_instance_id=iid)
            u["route"].append("finish")
            u["attributes"]["finish"] = "type"
            u["operation_instances"].append(visit)
            cut["topology"]["segments"][0]["operation_instance_ids"].append(iid)
            rows.append(dict(visit, order_id=u["order_id"], resource_ids=["final"],
                             start_s=60 + index * 60, end_s=120 + index * 60))
        result = verify_no_disturbance(cut, projection(cut, rows))
        self.assertTrue(result["passed"], result)

    def test_actual_end_before_shift_is_not_a_current_dispatch_lock(self):
        cut = progress_cut()
        report(cut, slot="A", start=-30, end=0)
        with self.assertRaises(ValueError):
            simulate_track(cut, planned(cut)[1:], {})

    def test_unapproved_running_visit_rejected_as_invalid_evidence(self):
        cut = progress_cut()
        report(cut, slot="A")
        del cut["executions"][0]["ends_at"]
        with self.assertRaises(ValueError):
            simulate_track(cut, planned(cut)[1:], {})

    def test_setup_evidence_can_be_compared_but_cannot_drive_replay(self):
        cut = progress_cut()
        ref = projection(cut, planned(cut))
        row = ref["operations"][0]
        row.update(setup_from="type", setup_to="type", setup_s=0, setup_cost=0)
        result = verify_no_disturbance(cut, ref)
        self.assertTrue(result["passed"], result)
        row["setup_cost"] = 5
        self.assertFalse(verify_no_disturbance(cut, ref)["passed"])
