"""K4.3 hand-calculated traces, independent of the forward event loop."""

from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from tests.unit.test_simulation_engine import snapshot
from twin_hub.simulation.equivalence import cut_binding, verify_no_disturbance
from twin_hub.simulation.engine import simulate_track


def visit(uid, start, end, op="cut", resources=("mill", "tool"), **extra):
    return dict(order_id="work", unit_id=uid, operation_id=op, operation_instance_id=f"{op}/{uid}",
                visit_index=1, route_version="", resource_ids=list(resources), start_s=start, end_s=end,
                release_s=extra.pop("release_s", end), locked=extra.pop("locked", False), **extra)


def reference(cut, operations, moves=()):
    return dict(binding=cut_binding(cut), operations=operations, buffer_events=list(moves),
                selected_order_ids=[o["order_id"] for o in cut["orders"]],
                material_lot_allocations=[])


def frozen(n=1):
    return dict(snapshot(n), snapshot_id="cut-a", revisions={"mes": "10"}, plant_namespace="test",
                source_id="test-peer", schedules=[])


def flow():
    cut = frozen(2)
    cut["plant"].update(planning_model="flow_sequence", horizon_s=60)
    for r, op in zip(cut["resources"], ["cut", "pack"]):
        r["role"] = op
    cut["processes"]["operations"][0]["required_roles"] = ["cut"]
    cut["processes"]["operations"].append(dict(operation_id="pack", required_roles=["pack"],
                                              duration_s=3, predecessor_ids=["cut"]))
    cut["units"][0]["route"] = ["cut", "pack"]
    cut["units"][1].update(route=["pack"], current_position=dict(kind="buffer", ref_id="b"))
    cut["buffers"] = [dict(buffer_id="b", upstream_ids=["mill"], downstream_ids=["tool"],
                           kind="fifo_lane", capacity=1, occupants=["1"], initial_occupancy=1,
                           lanes=[dict(lane_id="L", capacity=1, units=[dict(unit_id="1", position_index=0)])])]
    return cut


def move(uid, at, enter=False):
    return dict(kind="buffer_enter" if enter else "buffer_exit", buffer_id="b", lane_id="L",
                unit_id=uid, position_index=0, at_s=at, quantity_after=int(enter), order_id="work",
                operation_instance_id=("cut/" if enter else "pack/") + uid)


class NoDisturbanceTests(TestCase):
    def check(self, cut, ref, expected=True):
        before = deepcopy((cut, ref))
        report = verify_no_disturbance(cut, ref)
        self.assertEqual(report["passed"], expected, report)
        self.assertEqual((cut, ref), before)
        return report

    def test_midshift_locked_work_and_independent_duration(self):
        cut = frozen(2)
        cut["as_of"] = "2026-03-04T10:00:05+00:00"
        cut["executions"] = [dict(order_id="work", unit_id="0", operation_id="cut", resource_id="mill",
                                  state="running", actual_starts_at=cut["plant"]["shift_start"])]
        ref = reference(cut, [visit("0", 0, 10, locked=True), visit("1", 10, 20)])
        self.assertEqual(self.check(cut, ref)["shift_offset_s"], -5)
        ref["operations"][1].update(end_s=19, release_s=19)
        self.assertEqual(self.check(cut, ref, False)["category"], "trace_mismatch")

    def test_release_is_not_a_guaranteed_start(self):
        cut = frozen(2)
        self.check(cut, reference(cut, [visit("0", 0, 10), visit("1", 1, 11)]), False)

    def test_blocked_release_full_buffer_and_simultaneous_exit_entry(self):
        cut = flow()
        rows = [visit("0", 0, 10, resources=["mill"], release_s=14),
                visit("1", 14, 17, "pack", ["tool"]), visit("0", 17, 20, "pack", ["tool"])]
        ref = reference(cut, rows, [move("1", 14), move("0", 14, True), move("0", 17)])
        self.check(cut, ref)
        for field, value in [("quantity_after", 1), ("operation_instance_id", "cut/0"), ("at_s", 13)]:
            bad = deepcopy(ref)
            bad["buffer_events"][0][field] = value
            self.check(cut, bad, False)
        ref["buffer_events"].reverse()
        self.check(cut, ref, False)

    def test_zero_dwell_and_advance_changeover(self):
        cut = flow()
        cut["units"][0]["attributes"] = {"cut": "blue"}
        cut["resources"][0]["initial_setup"] = "red"
        cut["processes"]["sequence_setup"] = {"cut": {"red": {"blue": {"duration_s": 4}}}}
        rows = [visit("0", 5, 15, resources=["mill"], setup_start_s=1),
                visit("1", 0, 3, "pack", ["tool"]), visit("0", 15, 18, "pack", ["tool"])]
        ref = reference(cut, rows, [move("1", 0), move("0", 15, True), move("0", 15)])
        self.check(cut, ref)
        rows[0]["setup_start_s"] = 2
        self.check(cut, ref, False)

    def test_fail_closed_for_changed_cut_duplicate_missing_unsupported_and_bad_clocks(self):
        cut = frozen()
        ref = reference(cut, [visit("0", 0, 10)])
        self.check(cut, ref)
        for field, value in [("start_s", False), ("slot_id", "s"), ("visit_index", 2),
                             ("starts_at", cut["as_of"]), ("route_version", "other")]:
            bad = deepcopy(ref)
            bad["operations"][0][field] = value
            self.check(cut, bad, False)
        self.check(cut, dict(ref, operations=[]), False)
        self.check(cut, dict(ref, operations=ref["operations"] * 2), False)
        self.check(dict(cut, revisions={"mes": "11"}), ref, False)
        self.check(dict(cut, snapshot_id="other"), ref, False)
        cut["topology"] = {"batches": [{"batch_id": "b"}]}
        self.check(cut, reference(cut, ref["operations"]), False)

    def test_dropped_extra_duplicate_events_and_premature_stop(self):
        cut = frozen()
        ref = reference(cut, [visit("0", 0, 10)])
        good = simulate_track(cut, ref["operations"], {})
        events = good["events"]
        for change in [dict(events=events[1:]), dict(events=events + events[:1]),
                       dict(events=events + [dict(events[0], kind="unknown")]), dict(end_s=9),
                       dict(operations=[]), dict(violations=[dict(rule="max_wait_s")])]:
            with patch("twin_hub.simulation.equivalence.simulate_track", return_value=dict(good, **change)):
                self.check(cut, ref, False)

    def test_outside_order_must_keep_frozen_occupancy(self):
        cut = frozen(2)
        cut["units"][0]["order_id"] = "other"
        cut["orders"][0]["quantity"] = 1
        cut["orders"].append(dict(order_id="other", quantity=1))
        outside = dict(visit("0", 0, 10), order_id="other")
        cut["schedules"] = [dict(outside)]
        ref = dict(reference(cut, [outside, visit("1", 10, 20)]), selected_order_ids=["work"])
        self.check(cut, ref)
        outside.update(start_s=20, end_s=30, release_s=30)
        self.check(cut, ref, False)

    def test_repeat_visit_keeps_identity_and_version(self):
        cut = frozen()
        cut["units"][0].update(route=["cut", "cut"], route_version="v2")
        first = dict(visit("0", 0, 10), route_version="v2")
        second = dict(visit("0", 10, 20), operation_instance_id="cut/0#2", visit_index=2, route_version="v2")
        ref = reference(cut, [first, second])
        self.check(cut, ref)
        second["operation_instance_id"] = first["operation_instance_id"]
        self.check(cut, ref, False)

    def test_lot_identity_and_consumption_time(self):
        cut = frozen()
        cut["materials"] = dict(
            requirements=[dict(demand_id="d", order_id="work", operation_id="cut", quantity=1,
                               item_id="part", allowed_warehouse_ids=["w"], stock_uom="ea", consume_at="end")],
            supplies=[dict(supply_id="lot", item_id="part", warehouse_id="w", stock_uom="ea", available_s=0,
                           on_hand=1, available=1, reserved=0, blocked=0, warehouse_kind="source")])
        ref = reference(cut, [visit("0", 0, 10)])
        claim = dict(demand_id="d", order_id="work", unit_id="0", operation_id="cut",
                     operation_instance_id="cut/0", allocated_quantity=1, supply_id="lot",
                     item_id="part", warehouse_id="w", consume_at="end", consume_s=10)
        ref["material_lot_allocations"] = [claim]
        self.check(cut, ref)
        claim["consume_s"] = 9
        self.check(cut, ref, False)

    def test_same_second_causality_and_opening_inventory_are_checked(self):
        cut = flow()
        rows = [visit("0", 0, 10, resources=["mill"]),
                visit("1", 0, 3, "pack", ["tool"]), visit("0", 10, 13, "pack", ["tool"])]
        ref = reference(cut, rows, [move("1", 0), move("0", 10, True), move("0", 10)])
        self.check(cut, ref)
        track = simulate_track(cut, rows, {}, trace_transfers=True)
        events = track["events"]
        index = next(i for i, e in enumerate(events) if e["kind"] == "buffer_enter")
        events[index - 1], events[index] = events[index], events[index - 1]
        with patch("twin_hub.simulation.equivalence.simulate_track", return_value=track):
            self.check(cut, ref, False)
        cut["buffers"][0]["initial_occupancy"] = 0
        self.check(cut, reference(cut, rows, ref["buffer_events"]), False)
