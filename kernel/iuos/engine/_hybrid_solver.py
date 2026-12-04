"""A single shift clock for closed batches, finite FIFO handoffs and named processing slots."""

from collections import defaultdict
from dataclasses import asdict, dataclass
from itertools import pairwise

from iuos.domain.telemetry import telemetry_rejection
from ._batch_solver import BatchOperation, _Batches
from ._hybrid_windows import calendars, next_start, time_windows
from ._schedule_time import interval_window
from ._strategy import CoverageError


@dataclass(frozen=True, slots=True, kw_only=True)
class HybridOperation(BatchOperation):
    slot_id: str


def _reject(key):
    raise CoverageError("hybrid_plant", {"material_handoff": [key]})


class HybridSchedule(_Batches):
    operation_type = HybridOperation

    def __init__(self, model, graph, as_of, horizon):
        super().__init__(model, graph, as_of, horizon)
        topology = graph.topology
        segments = {s.planning_model: s.segment_id for s in topology.segments}
        self.segment = segments["discrete_job_shop"]
        self.flow_segment = segments["flow_sequence"]
        self.handoffs = sorted(topology.handoffs, key=lambda h: (h.available_s, h.lot_id, h.handoff_id))
        self.paths, self.bounds = time_windows(self)
        self.outages = dict(calendars(self))
        self.as_of = as_of
        self.rank = {op.operation_instance_id: i for i, op in enumerate(op for path in self.paths.values() for op in path)}
        self.pruned = 0
        self.starts, self.choices = {}, {}
        self.visits_by_resource = defaultdict(list)
        self.slots, self.occupations = defaultdict(list), defaultdict(list)
        for slot in sorted(topology.slots, key=lambda s: s.slot_id):
            self.slots[slot.resource_id].append(slot)

    def _calendar(self, start, end, windows, chosen=None):
        for a, b in windows:
            left, right = interval_window(a, b, self.origin, self.zone)
            if left >= right:
                raise ValueError("Invalid hybrid calendar interval")
            before = self.model.new_bool_var("before_outage")
            gate = [] if chosen is None else [chosen]
            self.model.add(end <= left).only_enforce_if([*gate, before])
            self.model.add(start >= right).only_enforce_if([*gate, ~before])

    def _assign_suffix(self, rid, op, start, end):
        key = op.operation_instance_id
        resource = self.graph.resources[rid]
        if not self.slots[rid] or key in self.choices:
            raise CoverageError("hybrid_plant", {"resource_slots": [key]})
        if not resource.is_available() or telemetry_rejection(resource, self.latest.get(rid), as_of=self.graph.synced_at):
            self.model.add_bool_or([])
        self._calendar(start, end, resource.unavailable_windows)
        self.starts[key] = start
        self.visits_by_resource[rid].append(key)
        self.choices[key] = {}
        lo, hi = self.bounds[key]
        self.model.add(start >= lo)
        self.model.add(start <= hi)
        for slot in self.slots[rid]:
            sid = slot.slot_id
            if next_start(lo, op.processing_s, self.outages[sid]) > hi:
                self.pruned += 1
                continue
            selected = self.model.new_bool_var(f"{key}/{sid}")
            self.choices[key][sid] = selected
            self._calendar(start, end, slot.unavailable_windows, selected)
            interval = self.model.new_optional_interval_var(start, op.processing_s, end, selected, sid)
            self.occupations[sid].append(interval)
        self.model.add_exactly_one(self.choices[key].values())

    def _symmetry(self, rid, slots):
        # Number interchangeable empty slots by first use in a fixed visit order.
        classes = defaultdict(list)
        for slot in slots:
            classes[slot.initial_setup, slot.unavailable_windows].append(slot.slot_id)
        keys = sorted(self.visits_by_resource[rid], key=self.rank.get)
        for names in classes.values():
            for first, second in pairwise(names):
                seen = 0
                for key in keys:
                    assigned = self.choices[key]
                    if first not in assigned:
                        continue
                    self.model.add(assigned[second] <= seen)
                    prefix = self.model.new_bool_var("first_slot_used")
                    self.model.add_max_equality(prefix, [seen, assigned[first]])
                    seen = prefix

    def _fifo(self):
        buffer, = self.graph.buffers
        capacity = buffer["capacity"]
        starts = []
        for i, handoff in enumerate(self.handoffs):
            if handoff.available_s < self.cut or handoff.buffer_id != buffer["buffer_id"]:
                _reject(handoff.handoff_id)
            batch = self.members[handoff.source_instance_id]
            release = self.phases[batch.batch_id]["release_s"]
            start = self.starts[handoff.target_instance_id]
            self.model.add(release + handoff.transfer_s <= handoff.available_s)
            self.model.add(start >= handoff.available_s + buffer["min_lag_s"])
            if starts:
                self.model.add(start >= starts[-1])
            # Under FIFO the (i-capacity)th unit must already have left before i is
            # admitted. This counts the admission itself even when i leaves immediately.
            if i >= capacity:
                self.model.add(starts[i-capacity] <= handoff.available_s)
            starts.append(start)

    def build(self):
        span = super().build()
        self._fifo()
        for rid, slots in self.slots.items():
            quota = self.graph.resources[rid].shift_quota
            if quota is not None:
                self.model.add(sum(self.usage[rid]) <= quota)
            for slot in slots:
                self.model.add_no_overlap(self.occupations[slot.slot_id])
            self._symmetry(rid, slots)
        return span

    def _identity(self, solver, op, batch_id):
        if batch_id:
            return dict(batch_id=batch_id, segment_id=self.segment, slot_id="")
        choices = self.choices[op.operation_instance_id]
        selected, = [sid for sid, flag in choices.items() if solver.boolean_value(flag)]
        return dict(batch_id="", segment_id=self.flow_segment, slot_id=selected)

    def result(self, solver):
        rows = tuple(dict(asdict(h), withdrawn_s=solver.value(self.starts[h.target_instance_id])) for h in self.handoffs)
        return {**super().result(solver), "handoffs": rows}

    def conflicts(self):
        return [*super().conflicts(), *(dict(constraint="material_handoff", object_id=h.handoff_id) for h in self.handoffs),
                *(dict(constraint="resource_slots", object_id=slot.slot_id) for slot in self.graph.topology.slots)]

    def run(self, cp, seconds, elapsed, search, mode):
        from ._hybrid_search import HybridSearch
        return HybridSearch(cp, self, search, mode).run(seconds, elapsed)
