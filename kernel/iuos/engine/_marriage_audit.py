"""Reconstruct component requirements and actual transfers independently of CP scheduling."""

from collections import Counter, defaultdict
from datetime import datetime

from iuos.domain.assembly import missing_assembly_orders, unit_visits
from iuos.domain.instances import default_instance_id
from iuos.domain.unit_isolation import held_slots
from ._schedule_time import job_clock


def physical_routes(routes, kits, declared):
    """Audit unfiltered source visits independently of the solver's alias selection."""
    delegated = defaultdict(set)
    for kit in kits:
        parent = kit["parent_unit_id"]
        path = routes.get(parent, ())
        for i, visit in enumerate(path):
            if (parent, i) in declared or visit.operation_instance_id != default_instance_id(visit.operation_id, parent):
                continue
            later = (op for op in path[i + 1:] if kit["operation_id"] in (op.operation_id, op.operation_instance_id))
            if not any(op.operation_id != visit.operation_id and any(
                    p in (visit.operation_id, visit.operation_instance_id) for p in op.predecessor_ids) for op in later):
                continue
            if any(child.operation_id == visit.operation_id for slot in kit["slots"]
                   for uid in slot["bound_unit_ids"] for child in routes.get(uid, ())):
                delegated[parent].add(i)
    return {uid: tuple(v for i, v in enumerate(path) if i not in delegated[uid]) for uid, path in routes.items()}


def audit_routes(graph):
    routes = unit_visits(graph)
    declared = {(u["unit_id"], i) for u in graph.units for i, ref in enumerate(u["route"])
                if u.get("operation_instances") or ref != routes[u["unit_id"]][i].operation_id}
    return physical_routes(routes, graph.assemblies, declared)


def candidate_checks(z3, graph, plan):
    units = {u["unit_id"]: u for u in graph.units}
    missing = missing_assembly_orders(graph, set(plan.order_ids))
    yield not missing, dict(invariant="assembly_kitting", reason="missing linked orders", orders=missing)
    yield from ownership_checks(units, graph.assemblies, orders=plan.order_ids or None)
    routes = audit_routes(graph)
    scheduled = {(op.unit_id, op.operation_instance_id): op for op in plan.operations}
    children = {uid for uid, u in units.items() if u["unit_kind"] == "subassembly"}
    held = held_slots(graph, "buffer")
    zones = [dict(zone, held_unit_ids=held.get(zone["buffer_id"], ())) for zone in graph.buffers]
    origin, _ = job_clock(graph, plan.shift_start, plan.plant_timezone)
    yield from transfer_checks(z3, graph.assemblies, routes, scheduled, zones,
                               bool(graph.planning.flow), children, origin)


def ownership_checks(units, kits, *, orders=None):
    for uid in units:
        kind = units[uid].get("unit_kind", "primary")
        parent = units[uid].get("parent_unit_id")
        yield (parent is None or kind == "subassembly" and parent in units), dict(invariant="subassembly_routing", unit_id=uid)
        chain = set()
        cursor = uid
        while cursor in units and cursor not in chain:
            chain.add(cursor)
            cursor = units[cursor].get("parent_unit_id")
        yield not cursor, dict(invariant="subassembly_routing", unit_id=uid, reason="parent cycle or missing parent")
    memberships = Counter(c for kit in kits for slot in kit["slots"] for c in slot["bound_unit_ids"])
    targets = Counter((kit["parent_unit_id"], kit["operation_id"]) for kit in kits)
    for kit in kits:
        key = kit["parent_unit_id"], kit["operation_id"]
        parent = units.get(key[0], {})
        if orders is not None and parent and parent.get("order_id", parent.get("order")) not in orders:
            continue
        target_ids = {r.get("operation_instance_id") for r in parent.get("operation_instances", ())}
        yield (targets[key] == 1 and (key[1] in parent.get("route", ()) or key[1] in target_ids)), dict(
            invariant="assembly_kitting", parent_unit_id=key[0], operation_id=key[1], reason="invalid marriage operation")
        names = Counter(slot["slot_id"] for slot in kit["slots"])
        yield bool(names), dict(invariant="assembly_kitting", parent_unit_id=key[0], reason="no component slots")
        ready = True
        for slot in kit["slots"]:
            detail = dict(parent_unit_id=key[0], operation_id=key[1], slot_id=slot["slot_id"])
            ids, count = slot["bound_unit_ids"], slot["quantity"]
            full = type(count) is int and count > 0 and len(ids) == count
            yield full, dict(invariant="component_shortage", required=count, bound=len(ids), **detail)
            yield names[slot["slot_id"]] == 1, dict(invariant="assembly_kitting", reason="duplicate slot", **detail)
            ready &= full
            for child_id in ids:
                child = units.get(child_id, {})
                valid = (child.get("unit_kind") == "subassembly" and child.get("parent_unit_id") == key[0]
                         and child.get("attributes", {}).get("item_id") in slot["compatible_types"])
                yield valid and memberships[child_id] == 1, dict(invariant="assembly_kitting", child_unit_id=child_id,
                                                                 reason="component type, ownership or exclusivity", **detail)
                normal = child.get("status") == "normal"
                yield normal, dict(invariant="component_shortage", child_unit_id=child_id, status=child.get("status"), **detail)
                ready &= normal and valid
        yield kit.get("kitting_ready") is ready, dict(invariant="assembly_kitting", parent_unit_id=key[0], reason="stale kitting status")


def _window(kit, slot, target, source):
    bounds = [kit, slot, target.parameters]
    lag = max([target.min_lag_s, *(r.get(k, 0) for r in bounds for k in ("transfer_lag_s", "min_lag_s"))])
    limits = [r["max_wait_s"] for r in bounds if r.get("max_wait_s") is not None]
    if limits and source is not None:
        lag = max(lag, source.min_lag_s)
    return lag, min(limits, default=None)


def transfer_checks(z3, kits, routes, scheduled, zones, flow, children, shift=None):
    """Each clock is taken from the signed dispatch rows. Buffer residence uses actual station assignment."""
    edges = defaultdict(list)
    delegated = defaultdict(set)
    refs = {(uid, ref): op for uid, steps in routes.items() for op in steps
            for ref in (op.operation_id, op.operation_instance_id)}
    terminal = {uid: steps[-1] for uid, steps in routes.items() if steps}
    for kit in kits:
        parent = kit["parent_unit_id"]
        target = refs.get((parent, kit["operation_id"]))
        if target is None or (parent, target.operation_instance_id) not in scheduled:
            continue  # Operation coverage checks any missing active parent visit.
        for slot in kit["slots"]:
            for uid in slot["bound_unit_ids"]:
                for visit in routes.get(uid, ()):
                    delegated[parent, visit.operation_id].add((uid, visit.operation_instance_id))
                source = terminal.get(uid)
                lag, maximum = _window(kit, slot, target, source)
                left = (uid, source.operation_instance_id) if source else None
                right = parent, target.operation_instance_id
                edges[left, right].append(("assembly_kitting", lag, maximum, uid))
    joins = {(kit["parent_unit_id"], kit["operation_id"]) for kit in kits}
    for uid, steps in routes.items():
        for i, target in enumerate(steps):
            right = uid, target.operation_instance_id
            if right not in scheduled:
                continue
            prior = {ref: op for op in steps[:i] for ref in (op.operation_id, op.operation_instance_id)}
            previous = {prior[p].operation_instance_id for p in target.predecessor_ids if p in prior}
            previous.update(refs[uid, p].operation_instance_id for p in target.predecessor_ids
                            if p not in prior and (uid, p) in refs and not delegated[uid, p])
            if i and (flow or not target.predecessor_ids and (uid in children or (uid, steps[i-1].operation_id) in joins)):
                previous.add(steps[i-1].operation_instance_id)
            for pred in previous:
                lag, maximum = _window({}, {}, target, refs[uid, pred])
                edges[(uid, pred), right].append(("precedence", lag, maximum, uid))
            for ref in target.predecessor_ids:
                if ref in prior:
                    continue
                for left in delegated[uid, ref]:
                    if (left, right) not in edges:
                        lag, maximum = _window({}, {}, target, refs[left])
                        edges[left, right].append(("precedence", lag, maximum, left[0]))
    pairs = {(before, after, uid) for (before, after), rules in edges.items() for _, _, _, uid in rules}
    for uid, route in routes.items():
        pairs.update(((uid, a.operation_instance_id), (uid, b.operation_instance_id), uid) for a, b in zip(route, route[1:]))
    yield from _check_edges(z3, edges, scheduled)
    yield from _buffer_checks(zones, pairs, scheduled, routes, shift)


def _check_edges(z3, edges, scheduled):
    for (before, after), rules in edges.items():
        source, target = scheduled.get(before), scheduled[after]
        start = target.start_s
        for name, lag, maximum, child in rules:
            data = dict(invariant=name, child_unit_id=child, parent_unit_id=after[0], operation_instance_id=after[1])
            if before and source is None:
                yield False, dict(data, reason="missing predecessor visit")
                continue
            finish = source.end_s if source else 0
            elapsed = z3.IntVal(start) - z3.IntVal(finish) if z3 else start - finish
            yield elapsed >= lag, dict(data, predecessor_end_s=finish, start_s=start, min_lag_s=lag)
            if maximum is not None:
                yield elapsed <= maximum, dict(data, reason="max_wait", predecessor_end_s=finish, start_s=start, max_wait_s=maximum)


def _buffer_stays(zone, pairs, scheduled, routes, shift, opening, held):
    incoming, outgoing = set(zone["upstream_ids"]), set(zone["downstream_ids"])
    entered = dict(zone.get("opening_entries_s", {}))
    for lane in zone.get("lanes", ()):
        for row in lane["units"]:
            if shift and row.get("entered_at"):
                entered[row["unit_id"]] = int((datetime.fromisoformat(row["entered_at"]) - shift).total_seconds())
    stays = set()
    for before, after, uid in pairs:
        first, second = scheduled.get(before), scheduled.get(after)
        if uid in held or not second or outgoing.isdisjoint(second.resource_ids):
            continue
        if first and incoming.intersection(first.resource_ids):
            stays.add((first.end_s, second.start_s, uid))
        elif before is None and uid in opening:
            stays.add((entered.get(uid) or 0, second.start_s, uid))
    for uid in opening - held - {uid for _, _, uid in stays}:
        for visit in routes.get(uid, ()):
            step = scheduled.get((uid, visit.operation_instance_id))
            if step and outgoing.intersection(step.resource_ids):
                stays.add((entered.get(uid) or 0, step.start_s, uid))
                break
    return stays


def _buffer_checks(zones, pairs, scheduled, routes, shift):
    for zone in zones:
        opening = set(zone.get("opening_occupants", zone.get("occupants", ())))
        held = set(zone.get("held_unit_ids", ()))
        rows = _buffer_stays(zone, pairs, scheduled, routes, shift, opening, held)
        released = {uid for _, _, uid in rows}
        occupancy = zone["initial_occupancy"] - len(opening & (released | held)) + len(held)
        if occupancy >= zone["capacity"] and rows:
            yield False, dict(invariant="finite_buffer", buffer_id=zone["buffer_id"], reason="no available transfer slot")
        for a, b, uid in rows:
            yield a + zone["min_lag_s"] <= b, dict(invariant="finite_buffer", buffer_id=zone["buffer_id"],
                                                    reason="minimum dwell", unit_id=uid, entered_s=a, departure_s=b)
        if not zone.get("resequence_policy", {}).get("allow_resequence", True):
            ordered = sorted(rows, key=lambda r: (r[0], r[2]))
            for first, second in zip(ordered, ordered[1:]):
                yield first[1] <= second[1], dict(invariant="buffer_fifo_order", buffer_id=zone["buffer_id"], units=(first[2], second[2]))
        times = {0, *(a for a, _, _ in rows)}
        for t in times:
            load = occupancy + sum(a <= t < b for a, b, _ in rows)
            yield load <= zone["capacity"], dict(invariant="finite_buffer", buffer_id=zone["buffer_id"], time_s=t, occupancy=load)
        if zone.get("intake_window_s") and zone.get("intake_limit"):
            for at in {e[0] for e in rows}:
                peak = sum(at <= a < at + zone["intake_window_s"] and uid not in opening for a, _, uid in rows)
                yield peak <= zone["intake_limit"], dict(invariant="buffer_intake_window", buffer_id=zone["buffer_id"], peak=peak)
