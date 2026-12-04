"""Discrete-event forward execution from a frozen plant state."""

from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from math import inf

from southbound_kit.mock_receiver.topology import normalized_resources

from .assemblies import Assemblies
from .buffers import Buffers
from .batch_trace import batch_track
from .calendar import Calendar, second
from .dispatch import destination, dispatch, readiness, update_waits, withdraw_inputs
from .disposition import admitted_units, isolation_violations, routable_units
from .materials import Materials
from .discrete import Discrete, extensions
from .discrete_intake import admit
from .routing import routing
from .sequence import Sequence
from .slot_sequence import prepare_slots
from .slot_routes import check_locked_edges, resolve_marriages
from .utilization import historical_utilization, observe_interval, spans
from .visits import identify_evidence, prepare_visits
from .wait_limits import wait_violations


@dataclass
class Occupancy:
    phase: str
    remaining: int
    buffer_id: str | None = None
    setup_remaining: dict = field(default_factory=dict)
    needs_inputs: bool = False


class Track:
    def __init__(self, snapshot, allocations, assumptions, reservations=None, *, trace_transfers=False, slots=None, discrete=None):
        self.slots, self.discrete = slots, discrete
        self.trace_transfers = trace_transfers
        self.sample = None
        snapshot = {**snapshot, "resources": list(normalized_resources(snapshot))}
        self.calendar = Calendar(snapshot, assumptions)
        self.flow = snapshot["plant"]["planning_model"] == "flow_sequence"
        self.tasks, self.locations, self.units, self.resources = routing(snapshot, allocations, self.calendar)
        transport = trace_transfers and self.flow and not snapshot.get("assemblies")
        self.buffers, self.kits = Buffers(snapshot, transport=transport), Assemblies(snapshot)
        self.transit = {}
        self.materials = Materials(snapshot, assumptions, self.tasks, reservations)
        self.sequence = slots or discrete or Sequence(snapshot)
        self.active, self.complete = {}, set()
        self.terminal_visits = {uid: self.tasks[self.locations[uid, op]] for uid, unit in self.units.items()
                                for op in unit["route"] if (uid, op) in self.locations}
        self.events, self.intervals, self.waits, self.unmet = [], [], [], []
        self.buffers.events = self.events
        self.reservations, self.last_intervals = [], {}
        self.waiting, self.starved = {}, {}
        self.issue_waits = {}
        self.held, self.held_capacity = {}, Counter()
        self.shift_usage = Counter()
        self.now = 0
        self.next_event = inf
        self.edges = sorted({self.calendar.horizon, *self.calendar.edges, *self.materials.arrivals})
        if slots:
            self.edges = sorted(slots.edges.union(self.edges))
        self.remaining_tasks = Counter(task.unit["unit_id"] for task in self.tasks.values())
        self.routable = routable_units(snapshot)
        self.spare_units, self.disposition_warnings = admitted_units(snapshot, allocations, self.routable)
        admitted = self.routable - self.spare_units
        self.pending = {t.key: t for t in sorted(self.tasks.values(), key=lambda t: (t.release, t.sequence))
                        if t.unit["unit_id"] in admitted and not t.actual}
        self._load_actuals()
        if slots or discrete:
            check_locked_edges(self)
        if discrete:
            discrete.check_history(self)
        for uid, unit in self.units.items():
            pos = unit.get("current_position")
            if uid not in self.held and uid not in self.routable and pos and pos["kind"] == "station":
                self.held[uid] = ([pos["ref_id"]], None)
        self.held_capacity.update(rid for group, _ in self.held.values() for rid in group)
        self._check_positions()
        self._check_actual_capacity()

    def _check_positions(self):
        stations = {uid: set(group) for uid, (group, _) in self.held.items()}
        for key in self.active:
            task = self.tasks[key]
            stations.setdefault(task.unit["unit_id"], set()).update(task.resources)
        for uid, unit in self.units.items():
            position = unit.get("current_position")
            if not position:
                continue
            ref, kind = position["ref_id"], position["kind"]
            if kind == "station":
                known = ref in self.resources and ref in stations.get(uid, ()) and not self.buffers.location(uid)
            elif kind == "buffer":
                known = uid not in stations and self.buffers.matches_position(uid, position)
            else:
                known = False
            if not known:
                raise ValueError(f"unmapped_unit_position for {uid} at {kind} {ref}")

    def _check_actual_capacity(self):
        changes = defaultdict(Counter)
        for task in self.tasks.values():
            if task.actual:
                for rid in task.resources:
                    changes[rid][task.start] += 1
                    changes[rid][task.end if task.end is not None else 0] -= 1
        occupied = Counter(self.held_capacity)
        occupied.update(rid for key in self.active for rid in self.tasks[key].resources)
        for rid, resource in self.resources.items():
            capacity = resource["capacity"]
            if resource["shift_quota"] is not None and self.shift_usage[rid] > resource["shift_quota"]:
                raise ValueError(f"Frozen MES actuals exceed shift_quota on {rid}")
            if occupied[rid] > capacity:
                raise ValueError(f"Frozen occupancy exceeds capacity on {rid}")
            count = 0
            for _, change in sorted(changes[rid].items()):
                count += change
                if count > capacity:
                    raise ValueError(f"Overlapping MES actuals exceed capacity on {rid}")

    def event(self, task, kind, when):
        self.events.append(dict(offset_s=when, kind=kind, unit_id=task.unit["unit_id"], order_id=task.unit["order_id"],
                                operation_id=task.spec["operation_id"], resource_ids=list(task.resources),
                                locked=task.actual is not None))

    def trace_transfer(self, task):
        if self.trace_transfers or self.discrete:
            self.events[-1].update(order_id=task.unit["order_id"], operation_instance_id=task.key[1])

    def _load_actuals(self):
        actuals = sorted((t for t in self.tasks.values() if t.actual),
                         key=lambda t: second(t.actual["actual_starts_at"], self.calendar.origin))
        latest = {t.unit["unit_id"]: t for t in actuals}
        for task in actuals:
            fact = task.actual
            task.start = second(fact["actual_starts_at"], self.calendar.origin)
            if task.start > 0:
                raise ValueError("MES actual starts after snapshot as_of")
            self.sequence.change(task)
            self.event(task, "operation_start", task.start)
            if fact["state"] == "completed":
                task.end = second(fact["actual_ends_at"], self.calendar.origin)
                if not task.start <= task.end <= 0:
                    raise ValueError("MES actual completion falls outside the frozen cut")
                self.event(task, "operation_complete", task.end)
                pos = task.unit.get("current_position")
                bid = destination(self, task)
                if (bid and latest[task.unit["unit_id"]] is task and pos and pos["kind"] == "station" and
                        pos["ref_id"] in task.resources and task.unit["unit_id"] in self.routable):
                    self.active[task.key] = Occupancy("blocked", 0, bid)
                else:
                    self.release(task, task.end)
            elif task.unit["unit_id"] in self.routable:
                worked = (self.slots.elapsed(self.calendar, task, task.start, 0) if self.slots
                          else self.calendar.elapsed_work(task.resources, task.start, 0))
                remaining = (self.sequence.remaining(task, worked) if self.slots or self.discrete
                             else fact.get("remaining_s", max(0, task.duration() - worked)))
                self.active[task.key] = Occupancy("running", remaining)
            else:
                self.held[task.unit["unit_id"]] = (task.resources, task.spec["operation_id"])
            if task.start < self.calendar.shift_end and (task.end is None or task.end > self.calendar.shift):
                self.shift_usage.update(task.resources)

    def release(self, task, when):
        task.released = when
        uid, _ = task.location
        self.remaining_tasks[uid] -= 1
        if not self.remaining_tasks[uid] and uid in self.routable:
            self.complete.add(uid)
            end = max(t.released for t in self.tasks.values() if t.unit["unit_id"] == uid)
            self.event(task, "unit_complete", end)

    def launch(self, task, group, before_start):
        task.resources = tuple(group)
        self.shift_usage.update(group)
        durations = self.sequence.change(task)
        setup = max(durations.values(), default=0)
        needs_inputs = before_start or bool(setup and self.kits.children(*task.location))
        if not needs_inputs:
            withdraw_inputs(self, task, group)
        if setup:
            self.active[task.key] = Occupancy("setup", setup, setup_remaining=durations, needs_inputs=needs_inputs)
            self.event(task, "setup_start", self.now)
        else:
            self._start(task)

    def _start(self, task):
        self.materials.consume(task.unit, task.spec["operation_id"], self.now)
        task.start = self.now
        self.event(task, "operation_start", self.now)
        self.active[task.key] = Occupancy("running", self.sample.start(task) if self.sample else task.duration())

    def slot_down(self, task):
        return self.slots and self.slots.down(self.slots.bound[task.key[1]], self.now)

    def settle_work(self):
        changed = False
        self.issue_waits.clear()
        for key, occupation in list(self.active.items()):
            if occupation.remaining:
                continue
            task = self.tasks[key]
            if occupation.phase == "setup":
                if self.slot_down(task) or any(self.calendar.down(rid, self.now) for rid in task.resources):
                    continue
                if occupation.needs_inputs:
                    reason, detail, wake = readiness(self, task, task.resources)
                else:
                    detail = self.materials.check(task.unit, task.spec["operation_id"], self.now)
                    reason, wake = "material_wait" if detail else None, None
                if reason:
                    self.issue_waits[key] = (reason, detail)
                    if wake is not None:
                        self.next_event = min(self.next_event, wake)
                    continue
                if occupation.needs_inputs:
                    withdraw_inputs(self, task, task.resources)
                self._start(task)
                changed = True
                continue
            if occupation.phase == "running":
                shortage = self.materials.check(task.unit, task.spec["operation_id"], self.now, "end")
                if shortage:
                    self.issue_waits[key] = ("material_wait", shortage)
                    continue
                self.materials.consume(task.unit, task.spec["operation_id"], self.now, "end")
                task.end = self.now
                self.event(task, "operation_complete", self.now)
                occupation.phase = "blocked"
                occupation.buffer_id = destination(self, task)
                target = occupation.buffer_id
                if target and (travel := self.buffers.zones[target].travel):
                    self.transit[key] = (self.now + travel, target)
                    occupation.buffer_id = None
            bid = occupation.buffer_id
            if bid and not admit(self, task, bid):
                continue
            self.release(task, self.now)
            del self.active[key]
            changed = True
        return changed

    def settle(self):
        # A withdrawal can release a blocked upstream slot and enable another start at the same second.
        while True:
            if self.sample:
                self.sample.check_budget()
            self.next_event = inf
            changed = self.settle_work()
            for key, (arrival, bid) in list(self.transit.items()):
                if arrival > self.now:
                    self.next_event = min(self.next_event, arrival)
                elif admit(self, self.tasks[key], bid):
                    del self.transit[key]
                    changed = True
            launched, waiting = dispatch(self)
            if not (launched or changed):
                break
        if not self.sample and any(at <= self.now for at, _ in self.transit.values()):
            raise ValueError("Transport reached a full buffer without a same-second withdrawal")
        update_waits(self, waiting | self.issue_waits)

    def advance(self):
        horizon = self.calendar.horizon
        if self.now >= horizon and (self.sample or not (self.pending or self.active or self.transit)):
            return False
        at = bisect_right(self.edges, self.now)
        end = min(self.next_event, self.edges[at] if at < len(self.edges) else inf)
        progressing = set()
        down = {rid for rid in self.resources if self.calendar.down(rid, self.now)}
        for key, occ in self.active.items():
            if (occ.remaining and occ.phase != "blocked" and down.isdisjoint(self.tasks[key].resources)
                    and not self.slot_down(self.tasks[key])):
                progressing.add(key)
                end = min(end, self.now + occ.remaining)
                if occ.phase == "setup":
                    end = min(end, self.now + min(v for v in occ.setup_remaining.values() if v))
        if end == inf:
            return False
        if end <= self.now:
            raise ValueError("Simulation has a nonpositive processing duration or event step")
        for bucket, row in spans(self, end, down):
            observe_interval(self, bucket, row)
        for key in progressing:
            occ = self.active[key]
            elapsed = end - self.now
            occ.remaining -= elapsed
            if occ.phase == "setup":
                occ.setup_remaining = {rid: max(0, left - elapsed) for rid, left in occ.setup_remaining.items()}
        self.now = end
        return True

    def run(self):
        while True:
            self.settle()
            if self.now == self.calendar.horizon:
                waiting = [self.tasks[k] for k in self.issue_waits]
                demand = ((t.unit, t.spec["operation_id"]) for t in (*self.pending.values(), *waiting))
                self.unmet = self.materials.unmet(demand, self.now)
            if not self.advance():
                break
        self.events.sort(key=lambda e: e["offset_s"])
        terminal = {"intervals": [], "reservations": []}
        down = {rid for rid in self.resources if self.calendar.down(rid, self.now)}
        for bucket, row in spans(self, self.now + 1, down):
            terminal[bucket].append(row)
        return dict(horizon_s=self.calendar.horizon, shift_end_s=self.calendar.shift_end,
                    end_s=self.now, intervals=self.intervals,
                    historical_utilization=historical_utilization(self),
                    reservations=self.reservations, terminal_intervals=terminal["intervals"],
                    terminal_reservations=terminal["reservations"],
                    operations=[t.record() for t in self.tasks.values()], waits=self.waits,
                    events=self.events, unmet=self.unmet,
                    material_lot_allocations=self.materials.issues,
                    spare_units=sorted(self.spare_units),
                    violations=self.sequence.violations(self.units, self.events) + wait_violations(self.tasks, self.now, self.kits)
                    + isolation_violations(self) + self.kits.violations(self))


def simulate_track(snapshot, allocations, assumptions, reservations=None, *, trace_transfers=False, sample=None):
    """Simulate a single allocation sequence on private resource, stock and buffer ledgers."""
    if snapshot["plant"]["planning_model"] == "hybrid_plant" or snapshot.get("topology", {}).get("batches"):
        if reservations or sample:
            raise ValueError("Reservations or sampling require a supported batch projection")
        return batch_track(snapshot, allocations, assumptions)
    discrete = Discrete(snapshot, allocations) if extensions(snapshot) else None
    if discrete:
        snapshot = discrete.project(snapshot)
    allocations, slots = prepare_slots(snapshot, allocations, assumptions)
    if slots and snapshot.get("assemblies"):
        snapshot = resolve_marriages(snapshot)
    frozen, rows, identities = prepare_visits(snapshot, allocations)
    track = Track(frozen, rows, assumptions, reservations, trace_transfers=trace_transfers, slots=slots, discrete=discrete)
    track.sample = sample
    evidence = identify_evidence(track.run(), identities)
    if slots:
        slots.identify(evidence)
    if discrete:
        discrete.identify(evidence)
    return evidence
