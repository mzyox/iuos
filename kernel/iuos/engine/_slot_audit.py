"""Reconstruct per-slot physical occupancy from the authoritative cut and MES observations."""

from collections import Counter, defaultdict

from iuos.domain.assembly import assembly_mode
from iuos.domain.flow_instances import flow_key, route_instance
from iuos.domain.instances import instance_key, same_instance
from ._execution_windows import locked_window, rolling_window, shift_anchor, shift_second
from ._schedule_time import interval_window


def slot_predecessor(line, uid, prior, end):
    """Merge omitted physical events with submitted rows in the immutable time prefix."""
    events = line["isolated_setup_history"]
    actual_start = next((start for start, _, unit, _, _ in events if unit == uid), None)
    for _, stop, _, setting, _ in events:
        if actual_start is not None and stop > actual_start:
            break
        if end is None or stop > end:
            prior, end = setting, stop
    return prior, end


def audit_slot_rows(scene, rid, sid, rows, units, progress, violations):
    stage = scene["lines"][rid]["stage"]
    locks, frontiers = progress
    anchor = shift_anchor(scene)
    windows = [(shift_second(a, anchor), shift_second(b, anchor))
               for a, b in scene.get("slot_windows", {}).get(sid, ())]
    windows.extend((a, b) for name, a, b in scene.get("slot_parent_windows", ()) if name == rid)
    previous_end = None
    for a, b, uid, _, _ in sorted(scene.get("slot_history", {}).get(sid, ())):
        if a >= b or previous_end is not None and a < previous_end:
            violations.append(f"{rid}/{sid}/{uid} has conflicting actuals")
        if any(start >= end or a < end and start < b for start, end in windows):
            violations.append(f"{rid}/{sid}/{uid} actual overlaps an outage")
        previous_end = b
    held = scene.get("held_slots", {}).get(sid, ())
    if len(held) > 1:
        violations.append(f"{rid}/{sid} held by multiple units")
    for row in rows:
        uid = row["unit"]
        if uid not in units or stage not in units[uid]["route"]:
            continue
        if (row.get("resource_id", rid) != rid or row.get("order_id", units[uid]["order"]) != units[uid]["order"]
                or "batch_id" in row):
            violations.append(f"{rid}/{uid} conflicts with parent, order or slot-only assignment")
        identity = route_instance(units[uid], stage, row.get("operation_instance_id"))
        if (any(type(row.get(k)) is not int for k in ("visit_index", "setup_s", "setup_cost"))
                or any(row.get(k) != v for k, v in identity.items())):
            violations.append(f"{rid}/{uid} has incomplete or inconsistent slot visit identity")
        lock = locks.get(flow_key(units[uid], stage, row.get("operation_instance_id")))
        if lock and getattr(lock, "slot_id", "") != sid:
            violations.append(f"{rid}/{uid} conflicts with the recorded slot")
        if held and (not lock or lock.state != "completed" and uid not in held):
            violations.append(f"{rid}/{sid} occupied by {held}")
        a, b = row.get("start_s"), row.get("end_s")
        setup = 0 if lock else row.get("setup_s")
        if any(type(t) is not int for t in (a, b, setup)):
            continue
        if not lock and a - setup < max(frontiers[None], frontiers.get((rid, sid), 0)):
            violations.append(f"{rid}/{sid}/{uid} setup starts before reported progress")
        if any(start >= end or a - setup < end and start < b for start, end in windows):
            violations.append(f"{rid}/{sid}/{uid} processing or setup overlaps an outage")


def _actual_window(graph, plan, anchor, rec, isolated):
    if isolated and rec.state == "running" and not rec.ends_at and not rec.actual_ends_at:
        start = shift_second(rec.actual_starts_at, anchor)
        if plan.as_of and start > shift_second(plan.as_of, anchor):
            raise ValueError(f"Isolated execution starts after the cut: {rec.execution_id}")
        return start, graph.planning.horizon_s
    window = locked_window(rec) if isolated and not plan.as_of else rolling_window(rec, plan.as_of)
    return tuple(shift_second(t.isoformat(), anchor) for t in window)


def _actuals(graph, plan, anchor, holds, history):
    planned = {instance_key(op): op for op in plan.operations}
    seen = set()
    inactive = {u["unit_id"] for u in graph.units if u["status"] in ("hold", "scrapped")}
    for unit in graph.units:
        pos = unit.get("current_position") or {}
        if pos.get("slot_id") and unit["status"] in ("hold", "scrapped"):
            holds[pos["slot_id"]].add(unit["unit_id"])
    for rec in graph.executions.values():
        if not rec.assignment_locked() or not getattr(rec, "slot_id", ""):
            continue
        sid, key = rec.slot_id, instance_key(rec)
        a, b = _actual_window(graph, plan, anchor, rec, key not in planned)
        if key in seen or b <= 0 or a >= b:
            raise ValueError(f"Duplicate or out-of-shift slot actual {key}")
        seen.add(key)
        history[sid].append((a, b, rec.unit_id, key))
        op = planned.get(key)
        if op and (not same_instance(op, rec) or getattr(op, "slot_id", "") != sid or
                   op.resource_ids != (rec.resource_id,) or (op.start_s, op.end_s) != (a, b)):
            raise ValueError(f"Locked slot visit changed {key}")
        if rec.state == "running":
            if not op or rec.unit_id in inactive:
                holds[sid].add(rec.unit_id)
            if holds[sid] - {rec.unit_id}:
                raise ValueError(f"Running and held units conflict on {sid}")
    for sid, occupants in holds.items():
        if len(occupants) > 1:
            raise ValueError(f"Multiple units held on {sid}")


def _outages(graph, slot, anchor):
    flow = graph.planning.flow
    parent = graph.resources[slot.resource_id]
    for a, b in parent.unavailable_windows:
        yield interval_window(a, b, anchor, flow.timezone)
    for a, b in getattr(slot, "unavailable_windows", ()):
        yield shift_second(a, anchor), shift_second(b, anchor)
    for row in getattr(slot, "reservations", ()):
        if row["effect"] == "capacity_only":
            yield shift_second(row["starts_at"], anchor), shift_second(row["ends_at"], anchor)


def slot_evidence(graph, plan):
    """Include omitted physical work in capacity and quota even when all demand is deferred."""
    if not getattr(graph, "topology", None):
        return
    anchor = shift_anchor(graph.planning.flow)
    holds, history = defaultdict(set), defaultdict(list)
    _actuals(graph, plan, anchor, holds, history)
    assigned = {instance_key(op) for op in plan.operations}
    usage = Counter()
    for slot in graph.topology.slots:
        rid, sid = slot.resource_id, slot.slot_id
        outages = tuple(_outages(graph, slot, anchor))
        last = None
        for a, b, _, key in sorted(history[sid]):
            if last is not None and a < last:
                raise ValueError(f"Overlapping actuals on {rid}/{sid}")
            if any(x >= y or a < y and x < b for x, y in outages):
                raise ValueError(f"Actual overlaps outage on {rid}/{sid}")
            last = b
            usage[rid] += key not in assigned
    for op in plan.operations:
        if any(type(getattr(op, field)) is not int for field in (
                "start_s", "end_s", "duration_s", "start_min", "end_min", "duration_min", "quantity", "visit_index")):
            raise ValueError("Non-integer slot assignment timing, quantity or visit")
        usage.update(op.resource_ids)
    for rid, count in usage.items():
        quota = graph.resources[rid].shift_quota
        if quota is not None and count > quota:
            raise ValueError(f"shift_quota exceeded on {rid}")
    return holds, history


def _launch_checks(z3, graph, plan, steps, anchor):
    """Final-stage options count physical primary launches, including every re-entry."""
    flow = graph.planning.flow
    if not flow.sliding_window_caps or not assembly_mode(graph):
        return
    units = {unit.id: unit for unit in flow.units if unit.unit_kind == "primary"}
    final = [op for op in plan.operations if op.unit_id in units and op.operation_id == flow.stages[-1]]
    final.sort(key=lambda op: (shift_second(op.starts_at, anchor), op.unit_id, op.operation_instance_id))
    for earlier, later in zip(final, final[1:]):
        a, b = steps[instance_key(earlier)][0], steps[instance_key(later)][0]
        tie = (earlier.unit_id, earlier.operation_instance_id) < (later.unit_id, later.operation_instance_id)
        yield "sliding_window_caps", z3.Or(a < b, z3.And(a == b, tie)), dict(operation=later.operation_instance_id)
    for rule in flow.sliding_window_caps:
        for index in range(len(final) - rule.window + 1):
            window = final[index:index + rule.window]
            count = z3.Sum([z3.If(rule.option in units[op.unit_id].options, 1, 0) for op in window])
            yield "sliding_window_caps", count <= rule.limit, dict(
                option=rule.option, operations=[op.operation_instance_id for op in window], limit=rule.limit)


def slot_checks(z3, plan, graph, steps):
    if not getattr(graph, "topology", None):
        return
    anchor = shift_anchor(graph.planning.flow)
    cutoff = max(0, shift_second(plan.as_of, anchor)) if plan.as_of else 0
    flow = graph.planning.flow
    units = {unit.id: unit for unit in flow.units}
    holds, history = slot_evidence(graph, plan)
    yield from _launch_checks(z3, graph, plan, steps, anchor)
    pending = defaultdict(list)
    actuals = {key for events in history.values() for _, _, _, key in events}
    for op in plan.operations:
        sid = getattr(op, "slot_id", "")
        if sid and instance_key(op) not in actuals:
            pending[sid].append(op)
    for slot in graph.topology.slots:
        rid, sid = slot.resource_id, slot.slot_id
        stage = flow.lines[rid].stage
        previous, frontier = slot.initial_setup, cutoff
        outages = tuple(_outages(graph, slot, anchor))
        for _, b, uid, _ in sorted(history[sid]):
            previous = units[uid].attributes[stage]
            frontier = max(frontier, b)
        for op in sorted(pending[sid], key=lambda x: shift_second(x.starts_at, anchor)):
            current = units[op.unit_id].attributes[stage]
            setup = flow.sequence_setup[stage][previous][current].seconds
            start, end = steps[instance_key(op)]
            details = dict(line=rid, slot_id=sid, operation=op.operation_instance_id, setup_s=setup)
            yield "unit_hold_scrapped", not holds[sid], details
            yield "sequence_setup", start - setup >= frontier, details
            for a, b in outages:
                valid = z3.And(a < b, z3.Or(end <= a, b <= start - setup))
                yield "unavailable_windows", valid, dict(details, start_s=a, end_s=b)
            previous, frontier = current, end
