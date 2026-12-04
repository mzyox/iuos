"""Resource intervals and elapsed MES utilization for a simulation track."""


def observe_interval(track, bucket, row):
    key = (bucket, *(v for k, v in row.items() if k not in ("start_s", "end_s")))
    last = track.last_intervals.get(key)
    if last and last["end_s"] == track.now:
        last["end_s"] = row["end_s"]
    else:
        track.last_intervals[key] = row
        (track.reservations if bucket == "reservations" else track.intervals).append(row)


def spans(track, end, down):
    clock = dict(start_s=track.now, end_s=end)
    for rid in sorted(down):
        yield "intervals", dict(**clock, resource_id=rid, state="down")
    if track.slots:
        for rid, sid in sorted(track.slots.windows):
            if rid not in down and track.slots.down((rid, sid), track.now):
                yield "intervals", dict(**clock, resource_id=rid, state="down", slot_id=sid,
                                        segment_id=track.slots.segment)
    for rid, (task, reason) in track.starved.items():
        yield "intervals", dict(**clock, resource_id=rid, state="starved", reason=reason,
                                unit_id=task.unit["unit_id"], operation_id=task.spec["operation_id"])
    for key, occ in track.active.items():
        task = track.tasks[key]
        uid, token = task.location
        group = task.resources
        for rid in group:
            row = dict(**clock, resource_id=rid, unit_id=uid, operation_id=token)
            if key in track.issue_waits:
                yield "intervals", dict(row, state="starved", reason=track.issue_waits[key][0])
            elif occ.phase == "blocked":
                yield "intervals", dict(row, state="blocked", buffer_id=occ.buffer_id)
            elif track.slot_down(task) or not down.isdisjoint(group):
                yield "reservations", dict(row, state="interrupted")
            elif occ.phase == "setup" and not occ.setup_remaining[rid]:
                yield "reservations", dict(row, state="setup_wait")
            else:
                yield "intervals", dict(row, state=occ.phase)
    for uid, (group, op) in track.held.items():
        for rid in group:
            yield "reservations", dict(**clock, resource_id=rid, unit_id=uid, operation_id=op,
                                       state="held", reason=track.units[uid]["status"])


def historical_utilization(track):
    # Only locked MES rows can contribute processing time in the elapsed portion of the shift.
    opening, cut = track.calendar.shift, min(0, track.calendar.shift_end)
    result = {}
    for rid, r in track.resources.items():
        seconds = track.calendar.elapsed_work([rid], opening, cut) if opening < cut else 0
        available = seconds * r["capacity"]
        if track.slots and opening < cut:
            for (parent, _), windows in track.slots.windows.items():
                if parent != rid:
                    continue
                available -= sum(track.calendar.elapsed_work([rid], max(opening, a), min(cut, b))
                                 for a, b in windows if a < cut and opening < b)
        result[rid] = dict(available_s=available, running_s=0)
    for task in track.tasks.values():
        if task.actual:
            start = max(opening, task.start)
            end = min(cut, task.end) if task.end is not None else cut
            if start < end:
                duration = (track.slots.elapsed(track.calendar, task, start, end) if track.slots
                            else track.calendar.elapsed_work(task.resources, start, end))
                for rid in task.resources:
                    result[rid]["running_s"] += duration
    return result
