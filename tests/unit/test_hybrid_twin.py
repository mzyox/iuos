"""K3.4a independently calculated phases, finite FIFO and terminal visit traces."""

from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from tests.fakes.hybrid_fixture import hybrid_cut
from tests.fakes.batch_fixture import report
from tests.fakes.coverage_cases import stamp
from tests.unit.test_batch_twin import phase
from twin_hub.simulation.engine import simulate_track
from twin_hub.simulation.equivalence import cut_binding, verify_no_disturbance
from twin_hub.simulation.playback import frame


def proof(cut, starts=(18, 18), slots=(0, 1), load=0):
    batch = dict(phase(cut, start=load), segment_id="prep")
    locked = cut["topology"]["batches"][0]["cycle"]["state"] != "formed"
    visits, records, events = [], [], []
    for unit, handoff, start, sid in zip(cut["units"], cut["topology"]["handoffs"], starts, slots, strict=True):
        upstream, downstream = unit["operation_instances"]
        visits.append(dict(upstream, order_id=unit["order_id"], quantity=1, locked=locked, resource_ids=["machine-form"],
                           segment_id="prep", slot_id="", batch_id=batch["batch_id"], start_s=load+3, end_s=load+13,
                           release_s=load+15))
        visits.append(dict(downstream, order_id=unit["order_id"], quantity=1, locked=False, resource_ids=["machine-finish"],
                           segment_id="finish", slot_id=f"slot-{sid}", batch_id="", start_s=start, end_s=start+4,
                           release_s=start+4))
        records.append(dict(handoff, withdrawn_s=start))
    population = 0
    points = []
    for i, row in enumerate(records):
        points.append((row["available_s"], 2*i, "buffer_enter", row))
        points.append((row["withdrawn_s"], 2*i+1, "buffer_exit", row))
    for at, _, kind, row in sorted(points):
        population += 1 if kind == "buffer_enter" else -1
        events.append(dict(kind=kind, buffer_id=row["buffer_id"], lot_id=row["lot_id"], handoff_id=row["handoff_id"],
                           at_s=at, quantity_after=population))
    return dict(binding=cut_binding(cut), operations=visits, batches=[batch], handoffs=records, buffer_events=events,
                material_lot_allocations=[], selected_order_ids=[o["order_id"] for o in cut["orders"]])


def hints(ref):
    return [dict(r, batch_phase=ref["batches"][0]) if r["batch_id"] else dict(r) for r in ref["operations"]]


class HybridTwinTests(TestCase):
    def check(self, cut, ref, passes=True):
        before = deepcopy((cut, ref))
        result = verify_no_disturbance(cut, ref)
        self.assertEqual(result["passed"], passes, result)
        self.assertEqual(before, (cut, ref))

    def test_two_zero_dwell_handoffs_use_one_fifo_position_sequentially(self):
        cut = hybrid_cut(capacity=1)
        ref = proof(cut)
        self.check(cut, ref)
        trace = simulate_track(cut, hints(ref), {})
        self.assertEqual([e["quantity_after"] for e in trace["events"] if "handoff_id" in e], [1, 0, 1, 0])
        self.assertEqual([r["withdrawn_s"] for r in trace["handoffs"]], [18, 18])
        self.assertFalse(trace["violations"])
        self.assertEqual(max(r["end_s"] for r in trace["operations"]), 22)

    def test_input_issues_quantity_route_lot_and_partial_cover_fail_closed(self):
        for key, value in (("quantity", True), ("input_quantity", 2), ("output_quantity", 0),
                           ("stock_uom", "kg"), ("lot_id", "lot-1"), ("target_instance_id", "finish/matrix-unit-1"),
                           ("available_s", 16), ("buffer_id", "missing"), ("transfer_s", -1)):
            cut = hybrid_cut()
            cut["topology"]["handoffs"][0][key] = value
            with self.subTest(key=key):
                self.check(cut, proof(cut), False)
        cut = hybrid_cut()
        ref = proof(cut)
        cut["topology"]["handoffs"].pop()
        self.check(cut, dict(ref, binding=cut_binding(cut)), False)

    def test_handoffs_and_event_ledger_cannot_echo_plan_values(self):
        cut = hybrid_cut()
        ref = proof(cut)
        for group, index, key, value in (("handoffs", 0, "withdrawn_s", 19), ("handoffs", 0, "input_quantity", True),
                                         ("operations", 1, "slot_id", "slot-1"), ("operations", 1, "end_s", 21),
                                         ("buffer_events", 0, "quantity_after", 2), ("buffer_events", 1, "lot_id", "wrong"),
                                         ("batches", 0, "release_s", 16), ("operations", 1, "segment_id", "prep")):
            bad = deepcopy(ref)
            bad[group][index][key] = value
            with self.subTest(group=group, key=key):
                self.check(cut, bad, False)
        for group in ("operations", "batches", "handoffs", "buffer_events"):
            for rows in (ref[group][1:], ref[group]*2):
                self.check(cut, dict(ref, **{group: rows}), False)

    def test_fifo_blocking_and_wait_cannot_be_bypassed(self):
        cut = hybrid_cut(capacity=1)
        self.check(cut, proof(cut, (19, 20)), False)
        cut = hybrid_cut()
        self.check(cut, proof(cut, (21, 20)), False)
        cut["buffers"][0]["min_lag_s"] = 2
        self.check(cut, proof(cut), False)
        self.check(cut, proof(cut, (20, 20)))
        cut["processes"]["operations"][1]["parameters"]["max_wait_s"] = 6
        self.check(cut, proof(cut, (20, 20)), False)

    def test_shifted_running_batch_buffer_playback_and_slot_windows(self):
        cut = hybrid_cut()
        report(cut, "running")
        cut["as_of"] = stamp(cut, 7)
        cut["topology"]["slots"][0]["unavailable_windows"] = [[stamp(cut, 17), stamp(cut, 21)]]
        ref = proof(cut, (21, 21))
        self.check(cut, ref)
        self.check(cut, proof(cut), False)
        raw = simulate_track(cut, hints(ref), {})
        self.assertEqual(raw["handoffs"][0]["available_s"], 11)
        self.assertEqual(frame(cut, raw, 12)["buffers"][0]["occupancy"], 2)
        active = frame(cut, raw, 14)
        self.assertEqual(active["buffers"][0]["occupancy"], 0)
        station = next(s for s in active["stations"] if s["resource_id"] == "machine-finish")
        self.assertEqual({r["slot_id"] for r in station["occupants"]}, {"slot-0", "slot-1"})
        self.assertEqual(raw["historical_utilization"]["machine-finish"]["available_s"], 14)

    def test_missing_and_reordered_observed_transfers_fail_independently(self):
        cut = hybrid_cut(capacity=1)
        ref = proof(cut)
        trace = simulate_track(cut, hints(ref), {})
        for mutation in ("remove", "position", "after_start", "identity", "quantity"):
            bad = deepcopy(trace)
            events = bad["events"]
            i = next(i for i, e in enumerate(events) if e["kind"] == "buffer_exit")
            if mutation == "remove":
                events.pop(i)
            elif mutation == "position":
                events[i]["position_index"] = 1
            elif mutation == "after_start":
                start = next(k for k, e in enumerate(events) if e["kind"] == "operation_start" and not e["batch_id"])
                events[i], events[start] = events[start], events[i]
            elif mutation == "identity":
                events[i]["operation_instance_id"] = "unknown"
            else:
                events[i]["quantity_after"] = False
            with self.subTest(mutation=mutation), patch("twin_hub.simulation.batch_equivalence.batch_track", return_value=bad):
                self.check(cut, ref, False)

    def test_certified_schedules_match_replay_and_what_if_with_shared_handling(self):
        from tests.fakes.hybrid_fixture import hybrid_candidate, hybrid_graph
        from iuos.app.what_if_api import _plan_rows, verified_replay
        from iuos.engine.verifier import verify_plan
        from twin_hub.simulation.runs import RunStore
        waiting = hybrid_cut(available=22)
        report(waiting, "running", waiting=True)
        waiting["topology"]["batches"][0]["cycle"]["unload_windows_s"] = [[18, 20]]
        reversed_lots = hybrid_cut(slots=1)
        reversed_lots["topology"]["handoffs"][0]["lot_id"] = "z"
        reversed_lots["topology"]["segments"].reverse()
        for cut, at in ((hybrid_cut(), 0), (hybrid_cut(size=3, capacity=1), 0), (reversed_lots, 0),
                        (hybrid_cut(groups=2, interval=2, capacity=4), 0), (waiting, 15)):
            with self.subTest(groups=len(cut["topology"]["batches"]), at=at):
                plan = hybrid_candidate(cut, at)
                cert = verify_plan(plan, hybrid_graph(cut))
                result = verified_replay(cut, plan, cert, cut_binding(cut))
                self.assertTrue(result["passed"], result)
                brief = RunStore().create(cut, _plan_rows(plan, cut))
                self.assertEqual(brief["metrics"]["candidate"]["makespan_s"], plan.makespan_s)
                self.assertEqual(len(brief["tracks"]["candidate"]["handoffs"]), len(cut["units"]))

    def test_every_suffix_requires_a_named_slot_and_its_own_clock(self):
        cut = hybrid_cut()
        ref = proof(cut)
        source = cut["processes"]["operations"][-1]
        cut["processes"]["operations"].append(dict(source, operation_id="pack", predecessor_ids=["finish"],
                                                   duration_s=5, required_roles=["pack"]))
        cut["resources"].append(dict(deepcopy(cut["resources"][-1]), resource_id="packing", role="pack"))
        for i, unit in enumerate(cut["units"]):
            sid = f"pack-{i}"
            cut["topology"]["slots"].append(dict(resource_id="packing", slot_id=sid, initial_setup="type"))
            iid = "pack/" + unit["unit_id"]
            visit = dict(unit["operation_instances"][-1], operation_id="pack", operation_instance_id=iid)
            unit["route"].append("pack")
            unit["operation_instances"].append(visit)
            cut["topology"]["segments"][1]["operation_instance_ids"].append(iid)
            ref["operations"].append(dict(visit, quantity=1, order_id=unit["order_id"], locked=False,
                                          slot_id=sid, segment_id="finish", batch_id="", resource_ids=["packing"],
                                          start_s=22, end_s=27, release_s=27))
        ref["binding"] = cut_binding(cut)
        self.check(cut, ref)
        ref["operations"][-1]["slot_id"] = "pack-0"
        self.check(cut, ref, False)

    def test_parent_calendar_and_quota_apply_across_both_physical_slots(self):
        cut = hybrid_cut()
        cut["resources"][-1]["unavailable_windows"] = [[stamp(cut, 18), stamp(cut, 20)]]
        self.check(cut, proof(cut), False)
        self.check(cut, proof(cut, (20, 20)))
        cut["resources"][-1]["shift_quota"] = 1
        self.check(cut, proof(cut, (20, 20)), False)
