"""Batch timeline emission on the observation clock, with one occupancy per physical resource."""

from .batch_clock import BatchClock
from .batch_input import BatchInput, CLOCKS
from .hybrid_clock import HybridClock, slot_intervals
from .hybrid_input import HybridInput

KINDS = ("batch_load_start", "batch_load_end", "batch_process_start", "batch_process_end",
         "batch_unload_start", "batch_release")


def _relative(row, offset):
    return {k: v - offset if k in CLOCKS else v for k, v in row.items()}


def _events(operations, batches, terminal):
    for batch in batches:
        ident = {k: v for k, v in batch.items() if k not in CLOCKS}
        for name, kind in zip(CLOCKS, KINDS, strict=True):
            yield dict(ident, kind=kind, offset_s=batch[name])
    for op in operations:
        ident = {k: v for k, v in op.items() if k not in CLOCKS}
        yield dict(ident, kind="operation_start", offset_s=op["start_s"])
        yield dict(ident, kind="operation_complete", offset_s=op["end_s"])
        if op["operation_instance_id"] in terminal:
            yield dict(ident, kind="unit_complete", offset_s=op["release_s"])


def _phases(clock, batches, operations):
    for batch in batches:
        members = [clock.data.visits[i] for i in batch["member_instance_ids"]]
        detail = dict(batch_id=batch["batch_id"], segment_id=batch["segment_id"], operation_id=members[0]["operation_id"],
                      member_unit_ids=[v["unit_id"] for v in members], member_instance_ids=batch["member_instance_ids"])
        machine, handler = batch["resource_id"], batch["handling_resource_id"]
        load, start, _, end, unload, release = (batch[k] for k in CLOCKS)
        for a, b, phase in ((load, start, "loading"), (unload, release, "unloading")):
            yield dict(detail, resource_id=machine, start_s=a, end_s=b, state="setup", phase=phase)
            yield dict(detail, resource_id=handler, start_s=a, end_s=b, state="running", phase=phase)
        yield dict(detail, resource_id=machine, start_s=start, end_s=end, state="running", phase="processing")
        if end < unload:
            yield dict(detail, resource_id=machine, start_s=end, end_s=unload, state="held", phase="awaiting_unload")
    for op in operations:
        if not op["batch_id"]:
            yield dict(op, resource_id=op["resource_ids"][0], state="running", phase="downstream")


def _intervals(clock, batches, operations, at):
    intervals, history, down = [], {}, []
    calendar = clock.calendar
    for rid, windows in calendar.windows.items():
        elapsed = calendar.elapsed_work([rid], calendar.shift, 0) if calendar.shift < 0 else 0
        history[rid] = dict(available_s=elapsed, running_s=0)
        for a, b in windows:
            if a < at and b > 0:
                intervals.append(dict(resource_id=rid, start_s=max(0, a), end_s=min(at, b), state="down"))
            if a <= at < b:
                down.append(dict(resource_id=rid, start_s=at, end_s=at+1, state="down"))
    for row in _phases(clock, batches, operations):
        a, b = row["start_s"], row["end_s"]
        if row["state"] == "running":
            history[row["resource_id"]]["running_s"] += max(0, min(0, b)-max(calendar.shift, a))
        if b > 0:
            intervals.append(dict(row, start_s=max(0, a)))
    return history, sorted(intervals, key=lambda r: (r["start_s"], r["resource_id"])), down


def batch_track(cut, allocations, assumptions, *, instructions_only=False):
    try:
        hybrid = cut["plant"]["planning_model"] == "hybrid_plant"
        data = (HybridInput if hybrid else BatchInput)(cut, allocations, instructions_only=instructions_only)
        clock = (HybridClock if hybrid else BatchClock)(cut, data, assumptions)
        rows = [_relative(clock.operations[iid], data.cutoff) for iid in sorted(clock.operations)]
        batches = [_relative(clock.phases[bid], data.cutoff) for bid in sorted(clock.phases)]
        terminal = {path[-1] for path in data.paths.values()}
        events = sorted(_events(rows, batches, terminal), key=lambda e: e["offset_s"])
        at = max(clock.calendar.horizon, max(r["release_s"] for r in rows))
        history, spans, down = _intervals(clock, batches, rows, at)
        trace = dict(horizon_s=clock.calendar.horizon, shift_end_s=clock.calendar.shift_end, end_s=at,
                    intervals=spans, historical_utilization=history, reservations=[], terminal_intervals=down,
                    terminal_reservations=[], operations=rows, waits=[], events=events, unmet=[],
                    material_lot_allocations=[], spare_units=[], violations=clock.violations, batches=batches)
        if hybrid:
            trace["handoffs"] = [dict(row, available_s=row["available_s"] - data.cutoff,
                                     withdrawn_s=row["withdrawn_s"] - data.cutoff) for row in clock.handoffs]
            # A release may share its second with the transfer and the new visit.
            events.extend(clock.moves())
            events.sort(key=lambda e: (e["offset_s"], _rank(e)))
            slot_intervals(clock, trace)
        return trace
    except (TypeError, KeyError, IndexError, AttributeError) as exc:
        raise ValueError("Incomplete or ambiguous batch replay evidence") from exc

def _rank(event):
    if event["kind"] in ("buffer_enter", "buffer_exit"):
        return 1
    return 2 if event["kind"] == "operation_start" and not event["batch_id"] else 0
