"""Forward placement in shift seconds. Resource intervals are half open."""

from collections import Counter
from math import inf

from .batch_input import CLOCKS, IDENTITY, number
from .calendar import Calendar


def _conflict(spans, start, end):
    return max((b for a, b in spans if a < end and start < b), default=None)


def _next(spans, windows, earliest, duration, actual=None):
    for a, b in sorted(windows):
        start = max(a, earliest) if actual is None else actual
        while a <= start and start + duration <= b:
            hit = _conflict(spans, start, start + duration)
            if hit is None:
                return start
            if actual is not None:
                break
            start = hit
    raise ValueError("No full, conflict-free phase window")


class BatchClock:
    def __init__(self, cut, data, assumptions):
        self.data = data
        self.calendar = Calendar(cut, assumptions)
        self.horizon = self.calendar.shift_end + data.cutoff
        self.floor = max(0, data.cutoff)
        self.spans = {rid: [(a + data.cutoff, b + data.cutoff) for a, b in spans]
                      for rid, spans in self.calendar.windows.items()}
        self.counts, self.violations = Counter(), []
        self.phases, self.operations = {}, {}
        for bid in sorted(data.batches, key=self.priority):
            self.schedule(bid)
        self.downstream()
        self.check_totals()

    def priority(self, bid):
        history = self.data.batches[bid]["cycle"]["actual"]
        hint = self.data.details.get(bid, {})
        return (not bool(history), history.get("load_start_s", hint.get("load_start_s", self.floor)), bid)

    def schedule(self, bid):
        batch, plan = self.data.batches[bid], self.data.details.get(bid, {})
        c = batch["cycle"]
        machine, handler = batch["resource_id"], c["handling_resource_id"]
        actual = c["actual"]
        fixed = actual.get("load_start_s")
        earliest = max(self.floor, number(plan.get("load_start_s", self.floor)))
        while True:
            load = _next(self.spans[handler], c["load_windows_s"], earliest, c["load_s"], fixed)
            start = load + c["load_s"]
            end = start + c["process_s"]
            ready = max(end, self.floor, number(plan.get("unload_start_s", end)))
            unload = _next(self.spans[handler], c["unload_windows_s"], ready, c["unload_s"],
                           actual.get("unload_start_s"))
            release = unload + c["unload_s"]
            hit = _conflict(self.spans[machine], load, release)
            if hit is None:
                break
            if fixed is not None or hit == inf:
                raise ValueError("Batch machine unavailable through physical release")
            earliest = hit
        self.spans[machine].append((load, release))
        self.spans[handler].extend(((load, start), (unload, release)))
        if end > 0:
            self.counts[machine] += len(batch["member_instance_ids"])
        clocks = dict(zip(CLOCKS, (load, start, start, end, unload, release), strict=True))
        if any(clocks[k] != v for k, v in actual.items()):
            raise ValueError("Contradictory locked batch phase")
        self.phases[bid] = dict({k: batch[k] for k in IDENTITY}, handling_resource_id=handler,
                                segment_id=self.data.segment, **clocks)
        for iid in batch["member_instance_ids"]:
            self.operations[iid] = dict(self.data.visits[iid], start_s=start, end_s=end, release_s=release,
                                        locked=bool(actual))

    def downstream(self):
        pending = {iid: prev for path in self.data.paths.values() for prev, iid in zip(path, path[1:])}
        while pending:
            ready = [iid for iid, prev in pending.items() if prev in self.operations]
            iid = min(ready, key=lambda k: (self.data.hints.get(k, self.floor), k))
            before = self.operations[pending.pop(iid)]
            row = self.data.visits[iid]
            rid, = row["resource_ids"]
            spec = self.data.specs[row["operation_id"]]
            lag = number(spec.get("min_lag_s", 0))
            earliest = max(self.floor, self.data.hints.get(iid, self.floor), before["release_s"], before["end_s"] + lag)
            duration = number(spec["duration_s"])
            if lag < 0 or duration < 1:
                raise ValueError("Invalid downstream timing")
            start = _next(self.spans[rid], [(0, inf)], earliest, duration)
            if start == inf:
                raise ValueError("No available downstream machine")
            end = start + duration
            wait = start - before["end_s"]
            limit = spec.get("parameters", {}).get("max_wait_s")
            if limit is not None and wait > number(limit):
                self.violations.append(dict(rule="max_wait_s", operation_instance_id=iid, wait_s=wait, max_wait_s=limit))
            self.spans[rid].append((start, end))
            self.counts[rid] += 1
            self.operations[iid] = dict(row, start_s=start, end_s=end, release_s=end, locked=False)

    def check_totals(self):
        for rid, count in self.counts.items():
            quota = self.data.resources[rid].get("shift_quota")
            if quota is not None and count > number(quota):
                self.violations.append(dict(rule="shift_quota", resource_id=rid, quantity=count))
        for order, path in self.data.paths.items():
            last = self.operations[path[-1]]["release_s"]
            if last > self.horizon:
                self.violations.append(dict(rule="horizon", order_id=order))
            if last > number(self.data.orders[order]["due_s"]):
                self.violations.append(dict(rule="hard_deadline", order_id=order))
