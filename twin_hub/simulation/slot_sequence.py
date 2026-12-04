"""Replay setup and run lengths per physical slot and sliding windows across final starts."""

from collections import Counter
from itertools import groupby

from twin_hub.common import second

from .calendar import _merged
from .sequence import Sequence, window_violations
from .slot_bindings import Bindings
from .slot_reservations import capacity_windows


def prepare_slots(snapshot, allocations, assumptions):
    if not snapshot.get("topology", {}).get("slots"):
        if any("slot_id" in r for r in allocations):
            raise ValueError("Missing slot declarations")
        return allocations, None
    try:
        bindings = Bindings(snapshot, assumptions)
        rows = bindings.project(snapshot, allocations)
        return rows, SlotSequence(snapshot, bindings)
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ValueError("Incomplete slot replay identity") from exc


class SlotSequence:
    def __init__(self, snapshot, bindings):
        self.bound, self.held, self.segment = bindings.bound, bindings.held, bindings.segment
        origin = second(snapshot["as_of"])
        self.tree = bindings.tree
        self.first, self.final = bindings.stages[0], bindings.stages[-1]
        self.windows, self.local, self.prefix = {}, {}, Counter()
        self.tables = snapshot["processes"].get("sequence_setup", {})
        self.rules = snapshot["processes"].get("sliding_window_caps", [])
        self.launches, self.setups, self.reserved = [], {}, {}
        self.approved = {row["operation_instance_id"]: row for row in snapshot.get("schedules", ())}
        external = capacity_windows(snapshot, bindings)
        for key, spec in sorted(bindings.slots.items()):
            rid, sid = key
            windows = spec.get("unavailable_windows", ()) if sid else ()
            spans = [(second(a) - origin, second(b) - origin) for a, b in windows]
            spans.extend((a - origin, b - origin) for a, b in external[key])
            if any(a >= b for a, b in spans):
                raise ValueError("Invalid slot outage")
            self.windows[key] = _merged(spans)
            machine = dict(bindings.parents[rid], initial_setup=spec.get("initial_setup", ""))
            if sid and machine["initial_setup"] not in self.tables.get(machine["role"], {}):
                raise ValueError("Unrecognized slot setup")
            self.local[key] = Sequence(dict(snapshot, resources=[machine]))
        self.edges = {t for spans in self.windows.values() for span in spans for t in span if t > 0}

    def down(self, key, now):
        return any(a <= now < b for a, b in self.windows[key])

    def elapsed(self, calendar, task, start, end):
        key = self.bound[task.key[1]]
        return calendar.elapsed_work(task.resources, start, end) - sum(
            calendar.elapsed_work(task.resources, max(start, a), min(end, b))
            for a, b in self.windows[key] if a < end and start < b)

    def remaining(self, task, worked):
        fact = task.actual
        approved = self.approved.get(task.key[1], {})
        stamps = [fact.get(k) or approved.get(k) for k in ("starts_at", "ends_at")]
        if not all(stamps):
            raise ValueError("Missing approved running window")
        start, end = map(second, stamps)
        duration = end - start
        if duration <= 0 or fact.get("actual_ends_at"):
            raise ValueError("Invalid approved running window")
        return duration if duration <= -task.start else max(0, duration - worked)

    def _setup(self, task):
        key = self.bound[task.key[1]]
        seq = self.local[key]
        rid = key[0]
        matrix = self.tables.get(rid, self.tables.get(seq.resources[rid]["role"], {}))
        source, target = seq.previous[rid], seq.label(task)
        if key[1] and seq.resources[rid]["role"] == self.first and target not in seq.resources[rid]["capabilities"]:
            raise ValueError("Physical line cannot process this first-stage family")
        if not matrix and not key[1]:
            return dict(setup_from=source, setup_to=target, setup_s=0, setup_cost=0)
        if target not in matrix.get(source, {}):
            raise ValueError("Missing slot changeover")
        change = matrix[source][target]
        if any(type(change.get(k)) is not int or change[k] < 0 for k in ("duration_s", "cost")):
            raise ValueError("Invalid slot changeover")
        return dict(setup_from=source, setup_to=target, setup_s=change["duration_s"], setup_cost=change["cost"])

    def durations(self, task, resources):
        return {self.bound[task.key[1]][0]: self._setup(task)["setup_s"]}

    def change(self, task):
        key = self.bound[task.key[1]]
        if task.actual:
            self.prefix[key] += 1
        if (self.tree and task.actual and task.actual["state"] == "running"
                and task.unit["status"] in ("hold", "scrapped")):
            self.reserved[task.key[1]] = self.remaining(task, -task.start)
        self.setups[task.key[1]] = self._setup(task)
        if task.unit["unit_kind"] == "primary" and task.spec["_definition"] == self.final:
            self.launches.append(task)
        return self.local[key].change(task)

    def violations(self, units, events):
        result = []
        for key, seq in self.local.items():
            rid, sid = key
            bounds = seq.bounds.get(rid)
            if not bounds:
                continue
            count = 0
            for value, group in groupby(seq.series[rid], lambda row: row[1]):
                ids = [uid for uid, _ in group]
                count += len(ids)
                if count > self.prefix[key] and not bounds["minimum"] <= len(ids) <= bounds["maximum"]:
                    extra = dict(slot_id=sid, segment_id=self.segment) if sid else {}
                    result.append(dict(rule="run_length_bounds", resource_id=rid, value=value, unit_ids=ids, **extra))
        ordered = sorted((t.start, t.unit["unit_id"], t.key[1]) for t in self.launches if t.start is not None)
        return result + window_violations(self.rules, units, [uid for _, uid, _ in ordered])

    def identify(self, track):
        for group in ("operations", "events", "intervals", "reservations", "waits", "terminal_intervals",
                      "terminal_reservations"):
            for row in track[group]:
                key = self.bound.get(row.get("operation_instance_id"))
                if group == "operations" and row.get("operation_instance_id") in self.reserved:
                    row["reservation_end_s"] = self.reserved[row["operation_instance_id"]]
                if group == "operations" and key and key[1]:
                    row.update(self.setups.get(row["operation_instance_id"], {}))
                if row.get("state") == "held":
                    key = self.held.get(row["unit_id"])
                if key and key[1]:
                    row.update(slot_id=key[1], segment_id=self.segment)
