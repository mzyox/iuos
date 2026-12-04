"""Place downstream visits on individual slot calendars and account for every transfer."""

from collections import deque
from math import inf

from twin_hub.common import timestamp

from .batch_clock import BatchClock, _next
from .batch_input import number


class HybridClock(BatchClock):
    def downstream(self):
        data = self.data
        self.booked = {sid: [(a + data.cutoff, b + data.cutoff) for a, b in windows]
                       for sid, windows in data.outages.items()}
        self.handoffs = []
        floor = self.floor
        for transfer in data.handoffs:
            source, target = transfer["source_instance_id"], transfer["target_instance_id"]
            available = transfer["available_s"]
            ready = self.operations[source]["release_s"] + transfer["transfer_s"]
            if ready > available:
                raise ValueError("Transfer availability precedes physical release and transport")
            floor = self.place(source, target, max(floor, available + data.zone.get("min_lag_s", 0)))
            self.handoffs.append(dict(transfer, withdrawn_s=floor))
        pending = {iid: prev for path in data.paths.values() for prev, iid in zip(path[1:], path[2:])}
        while pending:
            ready = [iid for iid, prev in pending.items() if prev in self.operations]
            iid = min(ready, key=lambda k: (data.hints.get(k, self.floor), k))
            self.place(pending.pop(iid), iid, self.floor)

    def place(self, source, target, ready):
        before = self.operations[source]
        visit = self.data.visits[target]
        spec = self.data.specs[visit["operation_id"]]
        rid, = visit["resource_ids"]
        duration, lag = number(spec["duration_s"]), number(spec.get("min_lag_s", 0))
        if duration < 1 or lag < 0:
            raise ValueError("Invalid line duration or minimum delay")
        earliest = max(ready, self.data.hints.get(target, self.floor), before["end_s"] + lag, before["release_s"])
        eligible = [visit["slot_id"]] if "slot_id" in visit else self.data.slots[rid]
        start, sid = min((_next(self.spans[rid] + self.booked[s], [(0, inf)], earliest, duration), s)
                         for s in eligible)
        if start == inf:
            raise ValueError("No usable downstream slot")
        end = start + duration
        wait = start - before["end_s"]
        limit = spec.get("parameters", {}).get("max_wait_s")
        if limit is not None and wait > number(limit):
            self.violations.append(dict(rule="max_wait_s", operation_instance_id=target, wait_s=wait, max_wait_s=limit))
        self.booked[sid].append((start, end))
        self.counts[rid] += 1
        self.operations[target] = dict(visit, start_s=start, end_s=end, release_s=end, slot_id=sid, locked=False)
        return start

    def moves(self):
        zone, queue = self.data.zone, deque()
        # FIFO withdrawals are monotone. Drain older stock before each new arrival,
        # including the preceding zero-dwell piece at this same second.
        for transfer in self.handoffs:
            while queue and queue[0]["withdrawn_s"] <= transfer["available_s"]:
                head = queue.popleft()
                yield self.event(head, len(queue), False)
            if len(queue) >= zone["capacity"]:
                raise ValueError("Physical handoff cannot enter a full buffer")
            queue.append(transfer)
            yield self.event(transfer, len(queue), True)
        while queue:
            head = queue.popleft()
            yield self.event(head, len(queue), False)

    def event(self, record, count, inbound):
        lane, = self.data.zone["lanes"]
        at = record["available_s" if inbound else "withdrawn_s"] - self.data.cutoff
        iid = record["source_instance_id" if inbound else "target_instance_id"]
        op = self.operations[iid]
        row = dict(kind="buffer_enter" if inbound else "buffer_exit", offset_s=at, buffer_id=record["buffer_id"],
                   position_index=count-1 if inbound else 0, lane_id=lane["lane_id"], quantity_after=count,
                   handoff_id=record["handoff_id"], lot_id=record["lot_id"], operation_instance_id=iid,
                   unit_id=op["unit_id"], order_id=op["order_id"])
        if inbound:
            row["entered_at"] = timestamp(self.data.origin + at)
        return row


def slot_intervals(clock, trace):
    """Subtract local outages once, excluding time already lost to a parent blackout."""
    calendar = clock.calendar
    for rid, slots in clock.data.slots.items():
        history = trace["historical_utilization"][rid]
        history["available_s"] *= len(slots)
        for sid in slots:
            for left, right in clock.data.outages[sid]:
                if left < 0 and right > calendar.shift:
                    history["available_s"] -= calendar.elapsed_work([rid], max(left, calendar.shift), min(right, 0))
                start, end = max(left, 0), min(right, trace["end_s"])
                for a, b in [*calendar.windows[rid], (end, end)]:
                    if start >= end:
                        break
                    if a > start:
                        trace["intervals"].append(dict(state="down", resource_id=rid, slot_id=sid,
                                                       start_s=start, end_s=min(a, end)))
                    start = max(start, b)
    trace["intervals"].sort(key=lambda r: (r["start_s"], r["resource_id"]))
