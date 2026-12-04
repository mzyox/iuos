"""Compare verified CP-SAT witnesses with the independent forward event loop."""

from copy import deepcopy
from dataclasses import replace
from unittest import TestCase

from iuos.adapters.southbound_graph import graph_from_cut
from iuos.app._flow_reference import flow_reference
from iuos.app.what_if_api import verified_replay
from iuos.engine.solver import plan_schedule
from iuos.engine.verifier import verify_plan
from tests.fakes.coverage_cases import FLOW, cut, stamp
from tests.fakes.slot_assembly_fixture import assembly_cut, reentry_cut
from tests.unit.test_slot_progress import progress_cut, hold, report
from twin_hub.simulation.equivalence import cut_binding, verify_no_disturbance


def make_reference(view):
    graph = graph_from_cut(view, 78, 10)
    plan = plan_schedule(graph, as_of=view["as_of"])
    cert = verify_plan(plan, graph)
    if not cert.verified:
        raise AssertionError(cert.violations)
    previous = deepcopy(view)
    ref = flow_reference(view, plan)
    if previous != view:
        raise AssertionError("Mutated the bound snapshot")
    return dict(ref, binding=cut_binding(view), selected_order_ids=list(plan.order_ids), material_lot_allocations=[])


def opening(view):
    unit, zone = view["units"][0], view["buffers"][0]
    uid = unit["unit_id"]
    unit.update(route=["finish"], initial_state="finish",
                current_position=dict(kind="buffer", ref_id="queue", lane_id="L1", position_index=0))
    zone.update(initial_occupancy=1, occupants=[uid])
    zone["lanes"][0]["units"] = [dict(unit_id=uid, position_index=0, entered_at=stamp(view, -10))]


class FlowReference(TestCase):
    def check(self, view):
        ref = make_reference(view)
        result = verify_no_disturbance(view, ref)
        self.assertTrue(result["passed"], result)
        return ref

    def test_legacy_zero_dwell(self):
        view = cut(FLOW)
        ref = self.check(view)
        self.assertEqual([(r["kind"], r["at_s"], r["quantity_after"]) for r in ref["buffer_events"]],
                         [("buffer_enter", 60, 1), ("buffer_exit", 60, 0),
                          ("buffer_enter", 120, 1), ("buffer_exit", 120, 0)])
        ref["buffer_events"].reverse()
        self.assertFalse(verify_no_disturbance(view, ref)["passed"])

    def test_frozen_opening_occupant_has_no_repeated_admission(self):
        view = cut(FLOW)
        opening(view)
        ref = self.check(view)
        self.assertEqual([r["kind"] for r in ref["buffer_events"]], ["buffer_exit", "buffer_enter", "buffer_exit"])

    def test_prefix_hold_and_cross_shift(self):
        for state in ("running", "completed", "held"):
            view = progress_cut()
            report(view, slot="A", start=-10, end=2 if state == "completed" else None)
            view["as_of"] = view["captured_at"] = stamp(view, 10)
            if state == "held":
                hold(view, 0, "A")
            with self.subTest(state=state):
                ref = self.check(view)
                self.assertEqual(sum(r["locked"] for r in ref["operations"]), int(state != "held"))

    def test_assembly_and_repeat_visits(self):
        for view in (assembly_cut(), reentry_cut()):
            rows = self.check(view)["operations"]
            self.assertEqual(len({r["operation_instance_id"] for r in rows}), 4)

    def test_setup_is_evidence_only(self):
        view = progress_cut()
        view["topology"]["slots"][0]["initial_setup"] = "cold"
        view["processes"]["sequence_setup"]["form"]["cold"] = {"type": dict(duration_s=6, cost=7)}
        ref = self.check(view)
        setup, = [r for r in ref["operations"] if "setup_start_s" in r]
        self.assertEqual((setup["setup_start_s"], setup["start_s"], setup["setup_cost"]), (0, 6, 7))
        setup["setup_cost"] += 1
        self.assertFalse(verify_no_disturbance(view, ref)["passed"])

    def test_transport_precedes_buffer_arrival(self):
        view = cut(FLOW, 1)
        view["buffers"][0]["min_lag_s"] = 2
        ref = self.check(view)
        self.assertEqual(ref["buffer_events"][0]["at_s"], 62)
        ref["buffer_events"][0]["at_s"] = 60
        self.assertFalse(verify_no_disturbance(view, ref)["passed"])

    def test_full_lane_simultaneous_exit_then_entry(self):
        view = cut(FLOW)
        opening(view)
        view["resources"][1]["unavailable_windows"] = [[stamp(view, 0), stamp(view, 60)]]
        ref = self.check(view)
        self.assertEqual([(r["kind"], r["at_s"]) for r in ref["buffer_events"][:2]],
                         [("buffer_exit", 60), ("buffer_enter", 60)])

    def test_wire_through_verified_gate(self):
        ordinary = cut(FLOW)
        ordinary.update(protocol_version="1.1", schema_version="1.1")
        for view in (ordinary, reentry_cut(), assembly_cut(), progress_cut()):
            with self.subTest(snapshot=view["snapshot_id"]):
                graph = graph_from_cut(view, 78, 10)
                plan = plan_schedule(graph, as_of=view["as_of"])
                result = verified_replay(view, plan, verify_plan(plan, graph), cut_binding(view))
                self.assertTrue(result["passed"], result)

    def test_unselected_aps_cannot_be_shifted(self):
        view = cut(FLOW)
        view["orders"][0]["quantity"] = 1
        view["orders"].append(dict(view["orders"][0], order_id="outside"))
        view["units"][0]["order_id"] = "outside"
        graph = graph_from_cut(view, 78, 10)
        full = plan_schedule(graph, as_of=view["as_of"])
        self.assertTrue(verify_plan(full, graph).verified)
        outside = view["units"][0]["unit_id"]
        # Partition the verified trace to test the projector independently of whole-shift CP admission.
        for op in full.operations:
            if op.order_id == "outside":
                view["schedules"].append(dict(order_id="outside", unit_id=outside, resource_ids=list(op.resource_ids),
                                              operation_id=op.operation_id.removesuffix("/" + outside),
                                              starts_at=op.starts_at, ends_at=op.ends_at))
        stages = {k: [r for r in seq if r["unit"] != outside] for k, seq in full.flow_result["stages"].items()}
        plan = replace(full, order_ids=("ORDER-A",), flow_result={"stages": stages},
                       operations=[o for o in full.operations if o.order_id != "outside"])
        ref = dict(flow_reference(view, plan), binding=cut_binding(view), selected_order_ids=["ORDER-A"],
                   material_lot_allocations=[])
        result = verify_no_disturbance(view, ref)
        self.assertTrue(result["passed"], result)
        next(r for r in ref["operations"] if r["order_id"] == "outside")["start_s"] += 1
        self.assertFalse(verify_no_disturbance(view, ref)["passed"])
