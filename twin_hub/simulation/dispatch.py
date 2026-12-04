"""Eligibility and material/buffer transfer at a dispatch decision."""

from collections import Counter

from .discrete_intake import transfer_units


def destination(track, task):
    keys = set(task.successors)
    uid, _ = task.location
    if not any(track.tasks[k].unit["unit_id"] == uid for k in keys):
        parent = track.locations.get(track.kits.parent_operation(uid))
        if parent is not None:
            keys.add(parent)
    planned = {rid for key in keys for group in track.tasks[key].choices for rid in group}
    stations = {rid for key in keys for rid in track.tasks[key].endpoints}
    return track.buffers.target(task.resources, planned) or track.buffers.target(task.resources, stations)


def _withdrawal(track, task, group):
    uid, op = task.location
    tokens = list(track.kits.children(uid, op))
    zone = track.buffers.location(uid)
    if zone and (track.flow or track.buffers.feeds(zone, task.endpoints)):
        tokens.extend(transfer_units(track, zone, uid))
    return track.buffers.withdrawal(tokens, group, track.now)


def readiness(track, task, group):
    now, op = track.now, task.spec
    uid, oid = task.location
    own = [track.tasks[k] for k in task.predecessors if track.tasks[k].unit["unit_id"] == uid]
    if any(t.released is None or t.key in track.transit for t in own):
        return "upstream_wait", [], None
    if marriage := track.kits.readiness(track, task):
        return marriage
    _, reason, wake, token = _withdrawal(track, task, group)
    if reason:
        return reason, [dict(unit_id=token, buffer_id=track.buffers.location(token))], wake
    preds = [track.tasks[k] for k in task.predecessors]
    if any(t.released is None for t in preds):
        return "upstream_wait", [], None
    if preds:
        lag = op.get("min_lag_s", 0) + op.get("transfer_s", op.get("parameters", {}).get("transfer_s", 0))
        bounded = "max_wait_s" in op.get("parameters", {})
        ready = max(max(t.released, t.end + max(lag, t.spec.get("min_lag_s", 0) if bounded else 0)) for t in preds)
        if now < ready:
            return "upstream_wait", [], ready
    shortage = track.materials.check(task.unit, oid, now)
    return ("material_wait", shortage, None) if shortage else (None, [], None)


def _available(track, group, occupied):
    return all(not track.calendar.down(rid, track.now) and
               occupied[rid] < track.resources[rid].get("capacity", 1) for rid in group)


def withdraw_inputs(track, task, group):
    tokens, _, _, _ = _withdrawal(track, task, group)
    for uid in tokens:
        track.buffers.pull(uid, track.now)
        track.trace_transfer(task)


def dispatch(track):
    occupied = Counter(track.held_capacity)
    occupied.update(rid for key in track.active for rid in track.tasks[key].resources)
    bound = track.slots.bound if track.slots else {}
    busy = {bound[track.tasks[k].key[1]] for k in track.active} if bound else set()
    if track.slots:
        busy.update(track.slots.held.values())
    waiting, stations = {}, {}
    launched = False
    for task in track.pending.values():
        slot = bound.get(task.key[1])
        if slot in busy or track.slot_down(task):
            continue
        before_start = task.release > track.now
        if before_start:
            # A dated flow visit reserves processing time. Its assigned station can prepare first.
            setup = (max(track.sequence.durations(task, task.choices[0]).values(), default=0)
                     if (track.flow or track.discrete) and track.sequence.tables and len(task.choices) == 1 else 0)
            if track.now < task.release - setup:
                track.next_event = min(track.next_event, task.release - setup)
                continue
        for group in task.choices:
            full = [rid for rid in group if track.resources[rid]["shift_quota"] is not None
                    and track.shift_usage[rid] >= track.resources[rid]["shift_quota"]]
            if full:
                waiting.setdefault(task.key, ("shift_quota", [dict(resource_id=rid) for rid in full]))
                continue
            if not _available(track, group, occupied):
                continue
            reason, detail, wake = (None, [], None) if before_start else readiness(track, task, group)
            if reason:
                waiting.setdefault(task.key, (reason, detail))
                for rid in group:
                    stations.setdefault(rid, (task, reason))
                if wake is not None:
                    track.next_event = min(track.next_event, wake)
                continue
            track.launch(task, group, before_start)
            occupied.update(group)
            if slot:
                busy.add(slot)
            launched = True
            break
    for key in track.active:
        track.pending.pop(key, None)
        waiting.pop(key, None)
    track.starved = {rid: item for rid, item in stations.items() if not occupied[rid]}
    return launched, waiting


def update_waits(track, waiting):
    for key in sorted(track.waiting.keys() | waiting.keys()):
        if track.waiting.get(key) == waiting.get(key):
            continue
        reason, detail = waiting.get(key, (None, []))
        uid, token = track.tasks[key].location
        track.waits.append(dict(kind="wait_start" if reason else "wait_end", offset_s=track.now,
                                unit_id=uid, operation_id=token, reason=reason, details=detail))
    track.waiting = waiting
