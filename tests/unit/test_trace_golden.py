"""K4.3 hand-computed event clocks and independent replay fault injections."""

from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from tests.fakes.batch_fixture import batch_cut
from tests.unit.test_batch_twin import phase, plan_rows, proof
from tests.unit.test_k31_twin_slots import planned, projection
from tests.unit.test_p3_equivalence import flow, frozen, move, reference, visit
from tests.unit.test_slot_progress import progress_cut
from twin_hub.simulation.engine import simulate_track
from twin_hub.simulation.equivalence import verify_no_disturbance


def opening():
    cut = flow()
    cut["as_of"] = "2026-03-04T10:00:05+00:00"
    cut["executions"] = [dict(order_id="work", unit_id="0", operation_id="cut", resource_id="mill",
                              actual_starts_at="2026-03-04T09:59:58+00:00", state="running")]
    cut["units"][0]["current_position"] = dict(kind="station", ref_id="mill")
    # Processing ends at shift second 8. The sole downstream lane is occupied until 12.
    rows = [visit("0", -2, 8, resources=["mill"], locked=True, release_s=12),
            visit("1", 12, 15, "pack", ["tool"]), visit("0", 15, 18, "pack", ["tool"])]
    return cut, reference(cut, rows, [move("1", 12), move("0", 12, True), move("0", 15)])


class GoldenTraceTests(TestCase):
    def assert_passes(self, cut, ref):
        result = verify_no_disturbance(cut, ref)
        self.assertTrue(result["passed"], result)

    def assert_rejected(self, cut, ref):
        result = verify_no_disturbance(cut, ref)
        self.assertFalse(result["passed"], result)

    def test_shifted_running_wip_and_blocked_release(self):
        cut, ref = opening()
        self.assert_passes(cut, ref)
        for key, value in (("locked", False), ("start_s", 0), ("end_s", 12), ("release_s", 8)):
            bad = deepcopy(ref)
            bad["operations"][0][key] = value
            self.assert_rejected(cut, bad)
        for changed in (ref["buffer_events"][1:], ref["buffer_events"] * 2, ref["buffer_events"][::-1]):
            self.assert_rejected(cut, dict(ref, buffer_events=changed))

    def test_zero_dwell_exit_needs_the_matching_admission_first(self):
        cut = flow()
        rows = [visit("0", 0, 10, resources=["mill"]), visit("1", 7, 10, "pack", ["tool"]),
                visit("0", 10, 13, "pack", ["tool"])]
        moves = [move("1", 7), move("0", 10, True), move("0", 10)]
        self.assert_passes(cut, reference(cut, rows, moves))
        self.assert_rejected(cut, reference(cut, rows, [moves[0], moves[2], moves[1]]))

    def test_parallel_slots_with_distinct_cycles_and_initial_setup(self):
        cut = progress_cut(100)
        parent = cut["resources"][0]
        parent["capacity"] = 1
        cut["resources"].append(dict(deepcopy(parent), resource_id="second"))
        slots = cut["topology"]["slots"]
        slots[1]["resource_id"] = "second"
        slots[0]["initial_setup"] = "blue"
        cut["processes"]["sequence_setup"]["form"]["blue"] = {"type": dict(cost=1, duration_s=7)}
        cut["processes"]["operations"][0]["parameters"] = {"resource_cycle_s": {"machine-form": 60, "second": 43}}
        rows = planned(cut)
        rows[0].update(start_s=7, end_s=67, setup_start_s=0)
        rows[1].update(resource_ids=["second"], end_s=43)
        self.assert_passes(cut, projection(cut, rows))
        rows[1]["end_s"] = 60
        self.assert_rejected(cut, projection(cut, rows))

    def test_unselected_schedule_and_scope_are_exact(self):
        cut = frozen(2)
        cut["orders"][0]["quantity"] = 1
        cut["orders"].append(dict(order_id="other", quantity=1))
        cut["units"][0]["order_id"] = "other"
        outside = dict(visit("0", 0, 10), order_id="other")
        cut["schedules"] = [dict(outside)]
        ref = dict(reference(cut, [outside, visit("1", 10, 20)]), selected_order_ids=["work"])
        self.assert_passes(cut, ref)
        self.assert_rejected(cut, dict(ref, operations=ref["operations"][1:]))
        self.assert_rejected(cut, dict(ref, selected_order_ids=["work", "work"]))
        cut["schedules"][0]["route_version"] = "stale"
        self.assert_rejected(cut, dict(reference(cut, ref["operations"]), selected_order_ids=["work"]))

    def test_completed_unit_identity_and_observation_clock_cannot_be_forged(self):
        cut = frozen()
        ref = reference(cut, [visit("0", 0, 10)])
        good = simulate_track(cut, ref["operations"], {})
        for field, value in (("locked", True), ("resource_ids", ["mill"]), ("visit_index", 2),
                             ("route_version", "stale"), ("operation_id", "pack")):
            bad = deepcopy(good)
            bad["events"][-1][field] = value
            with self.subTest(field=field), patch("twin_hub.simulation.equivalence.simulate_track", return_value=bad):
                self.assert_rejected(cut, ref)
        for changed in (dict(shift_end_s=39), dict(horizon_s=40.0), dict(end_s=39)):
            with patch("twin_hub.simulation.equivalence.simulate_track", return_value=dict(good, **changed)):
                self.assert_rejected(cut, ref)

    def test_batch_trace_requires_full_replay_and_physical_member_identity(self):
        cut = batch_cut()
        phases = [phase(cut)]
        ref = proof(cut, phases)
        self.assert_passes(cut, ref)
        trace = simulate_track(cut, plan_rows(cut, phases), {})
        for change in (dict(end_s=15), dict(unmet=["unmet"]), dict(events=trace["events"][::-1]),
                       dict(events=trace["events"][1:]), dict(events=trace["events"] * 2),
                       dict(material_lot_allocations=[{}]), dict(spare_units=["unit"])):
            with self.subTest(keys=list(change)), patch("twin_hub.simulation.batch_equivalence.batch_track",
                                                       return_value=dict(trace, **change)):
                self.assert_rejected(cut, ref)
        for key, value in (("locked", True), ("unit_id", "wrong"), ("segment_id", "other")):
            bad = deepcopy(trace)
            next(e for e in bad["events"] if e["kind"] == "operation_start")[key] = value
            with self.subTest(key=key), patch("twin_hub.simulation.batch_equivalence.batch_track", return_value=bad):
                self.assert_rejected(cut, ref)
    def test_transport_releases_the_source_before_admission(self):
        cut = flow()
        cut["buffers"][0]["min_lag_s"] = 4
        cut["units"].append(dict(deepcopy(cut["units"][0]), unit_id="2"))
        cut["orders"][0]["quantity"] = 3
        rows = [visit("0", 0, 10, resources=["mill"]), visit("2", 10, 20, resources=["mill"]),
                visit("1", 11, 14, "pack", ["tool"]), visit("0", 14, 17, "pack", ["tool"]),
                visit("2", 24, 27, "pack", ["tool"])]
        moves = [move("1", 11), move("0", 14, True), move("0", 14), move("2", 24, True), move("2", 24)]
        self.assert_passes(cut, reference(cut, rows, moves))
        moves[1]["at_s"] = 11
        self.assert_rejected(cut, reference(cut, rows, moves))

    def test_soak_rack_waits_in_storage(self):
        cut = flow()
        cut["buffers"][0].update(kind="soak_rack", min_lag_s=4)
        rows = [visit("0", 0, 10, resources=["mill"]), visit("1", 4, 7, "pack", ["tool"]),
                visit("0", 14, 17, "pack", ["tool"])]
        moves = [move("1", 4), move("0", 10, True), move("0", 14)]
        self.assert_passes(cut, reference(cut, rows, moves))

    def test_hidden_held_history_is_still_validated_against_mes(self):
        from tests.fakes.coverage_cases import stamp
        from tests.unit.test_slot_progress import hold, report
        cut = progress_cut()
        report(cut, slot="A")
        hold(cut, 0, "A")
        cut["as_of"] = stamp(cut, 10)
        rows = planned(cut)[1:]
        rows[0].update(start_s=10, end_s=70)
        ref = projection(cut, rows)
        self.assert_passes(cut, ref)
        trace = simulate_track(cut, rows, {}, trace_transfers=True)
        for events in (trace["events"][1:], trace["events"][:1] + trace["events"]):
            with patch("twin_hub.simulation.equivalence.simulate_track", return_value=dict(trace, events=events)):
                self.assert_rejected(cut, ref)
        trace["operations"][0]["slot_id"] = "B"
        with patch("twin_hub.simulation.equivalence.simulate_track", return_value=trace):
            self.assert_rejected(cut, ref)

    def test_simulator_cannot_remove_or_reassign_buffer_positions(self):
        cut, ref = opening()
        trace = simulate_track(cut, ref["operations"][1:], {}, trace_transfers=True)
        for key, value in (("position_index", False), ("entered_at", cut["as_of"]), ("lane_id", "nonexistent")):
            bad = deepcopy(trace)
            event = next(e for e in bad["events"] if e["kind"] == "buffer_enter")
            event[key] = value
            with self.subTest(key=key), patch("twin_hub.simulation.equivalence.simulate_track", return_value=bad):
                self.assert_rejected(cut, ref)
