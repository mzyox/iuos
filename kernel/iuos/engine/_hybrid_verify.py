"""Audit the joined batch, transfer and slotted finishing witness on a single clock."""

from collections import Counter
from dataclasses import asdict
from heapq import heappop, heappush

from iuos.domain import canonical_json
from ._batch_verify import _Audit, _prove, _unique
from ._execution_windows import shift_second


class _HybridAudit(_Audit):
    result_fields = {"batches", "handoffs"}

    def __init__(self, z3, graph, plan):
        topology = graph.topology
        segments = _unique(topology.segments, "planning_model")
        if set(segments) != {"discrete_job_shop", "flow_sequence"}:
            raise ValueError("Hybrid proof requires a closed batch followed by slotted processing")
        super().__init__(z3, graph, plan, segments["discrete_job_shop"])
        self.suffix = segments["flow_sequence"]
        self.slots = _unique(topology.slots, "slot_id")
        self.capacity = Counter(s.resource_id for s in self.slots.values())
        before, after = self.segment.operation_instance_ids, self.suffix.operation_instance_ids
        self.visit_ids.update(after)
        self.check("hybrid_segment", self.segment.segment_id != self.suffix.segment_id
                   and len(self.visit_ids) == len(before) + len(after))
        self.zone, = graph.buffers
        self.withdrawals = []

    def location(self, op, batch):
        rid, = op.resource_ids
        if batch:
            return op.slot_id == "" and rid not in self.capacity and super().location(op, batch)
        slot = self.slots[op.slot_id]
        self.slot_by_visit[rid, op.operation_instance_id] = op.slot_id
        for a, b in slot.unavailable_windows:
            lo, hi = shift_second(a, self.origin), shift_second(b, self.origin)
            self.check("slot_availability", self.z3.Or(self.z3.IntVal(op.end_s) <= lo,
                       self.z3.IntVal(op.start_s) >= hi), slot_id=op.slot_id, operation=op.operation_instance_id)
        return (rid == slot.resource_id and op.batch_id == "" and op.segment_id == self.suffix.segment_id
                and op.operation_instance_id in self.suffix.operation_instance_ids)

    def routes(self):
        super().routes()
        edges = {}
        for unit in self.graph.units:
            source, target, *_ = (v["operation_instance_id"] for v in unit["operation_instances"])
            edges[source] = target
        self.check("hybrid_segment", set(edges) == set(self.members) == set(self.segment.operation_instance_ids))
        ordered = sorted(self.graph.topology.handoffs, key=lambda h: (h.available_s, h.lot_id, h.handoff_id))
        _unique(ordered, "handoff_id")
        _unique(ordered, "lot_id")
        self.check("material_handoff", len(ordered) == len(edges) and
                   {h.source_instance_id: h.target_instance_id for h in ordered} == edges)
        expected, departures = [], []
        for handoff in ordered:
            source, target = handoff.source_instance_id, handoff.target_instance_id
            src, dst = self.ops[source], self.ops[target]
            expected.append(dict(asdict(handoff), withdrawn_s=dst.start_s))
            self.handoff(handoff, src, dst)
            start = self.z3.IntVal(dst.start_s)
            self.buffer(handoff, start, departures)
            departures.append(start)
        self.check("material_handoff", canonical_json(expected) == canonical_json(self.plan.flow_result["handoffs"]))

    def handoff(self, h, src, dst):
        z3, zone = self.z3, self.zone
        group, _, _, release = self.members[h.source_instance_id]
        valid = (h.buffer_id == zone["buffer_id"] and src.unit_id == dst.unit_id and src.order_id == dst.order_id
                 and src.resource_ids[0] in zone["upstream_ids"] and dst.resource_ids[0] in zone["downstream_ids"]
                 and h.stock_uom == group.stock_uom == "ea" and bool(h.material_id)
                 and all(type(n) is int for n in (h.output_quantity, h.quantity, h.input_quantity, h.available_s, h.transfer_s)))
        self.check("material_handoff", valid, handoff_id=h.handoff_id)
        supplied, sent, used = map(z3.IntVal, (h.output_quantity, h.quantity, h.input_quantity))
        self.check("material_balance", z3.And(supplied == src.quantity, supplied == sent, sent == used,
                   used == dst.quantity, sent == 1), handoff_id=h.handoff_id)
        arrival = z3.IntVal(h.available_s)
        self.check("handoff_timing", z3.And(h.transfer_s >= 0, arrival >= self.cut, arrival >= release + h.transfer_s,
                   arrival + zone.get("min_lag_s", 0) <= dst.start_s), handoff_id=h.handoff_id)

    def buffer(self, h, start, previous):
        z3, zone = self.z3, self.zone
        lane, = zone["lanes"]
        empty = (zone["kind"] == "fifo_lane" and not zone["occupants"] and not lane["units"]
                 and not zone.get("initial_occupancy", 0))
        # Older departures at this second are complete before admission. A zero-dwell lot needs one free place.
        while self.withdrawals and self.withdrawals[0] <= h.available_s:
            heappop(self.withdrawals)
        busy = z3.IntVal(len(self.withdrawals))
        heappush(self.withdrawals, start.as_long())
        self.check("finite_buffer", z3.And(empty, busy + 1 <= min(zone["capacity"], lane["capacity"])),
                   buffer_id=h.buffer_id, handoff_id=h.handoff_id)
        if previous:
            self.check("fifo", previous[-1] <= start, buffer_id=h.buffer_id, handoff_id=h.handoff_id)


def verify_hybrid(z3, graph, plan, limit):
    return _prove(_HybridAudit(z3, graph, plan), limit)
