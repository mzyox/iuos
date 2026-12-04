"""Coverage evidence for physical units, buffers and confirmed station occupancy."""

from collections import defaultdict
from .assembly import binding_failures, dynamic_bindings, marriage_buffers, opening_marriage

from .unit_isolation import held_slots, isolation_rows, running_isolated


def _single_unit_transfers(graph, zone):
    counts = defaultdict(int)
    deferred = set()
    for unit in graph.units:
        if unit["status"] in ("hold", "scrapped"):
            deferred.add(unit["order_id"])
            continue
        position = unit.get("current_position") or {}
        if position.get("kind") == "buffer" and position.get("ref_id") == zone.buffer_id:
            return False
        route = unit["route"]
        if zone.upstream not in route and zone.downstream not in route:
            continue
        if (unit["unit_kind"] != "primary" or route.count(zone.upstream) != 1 or route.count(zone.downstream) != 1
                or route.index(zone.upstream) >= route.index(zone.downstream)):
            return False
        counts[unit["order_id"]] += 1
    endpoints = {zone.upstream, zone.downstream}
    processes = {pid for pid, process in graph.processes.items()
                 if any(op.operation_id in endpoints for op in process.operations)}
    expected = {order.order_id for order in graph.orders.values() if order.process_key in processes}
    return expected <= counts.keys() | deferred and all(
        count == 1 and graph.orders[oid].quantity == 1 for oid, count in counts.items())


def discrete_fifo_buffers(graph):
    """Empty, single FIFO lanes whose transfers map one-to-one to order operations."""
    if graph.planning.flow is not None:
        return ()
    rows = {row["buffer_id"]: row for row in graph.buffers}
    result = []
    fixed = held_slots(graph, "buffer")
    for zone in graph.planning.inter_stage_buffers:
        row = rows.get(zone.buffer_id)
        if not row or row["kind"] != "fifo_lane":
            continue
        full = set(fixed.get(zone.buffer_id, ())) == set(row.get("occupants", ())) and len(fixed.get(zone.buffer_id, ())) >= zone.capacity
        if not full and (zone.initial_occupancy or row.get("occupants") or row.get("occupancy")):
            continue
        lanes = row.get("lanes", ())
        policy = row.get("resequence_policy", {})
        if (len(lanes) != 1 or lanes[0]["capacity"] != zone.capacity or lanes[0]["units"] and not full
                or policy.get("allow_resequence") is not False or policy.get("max_swap_window") != 0):
            continue
        if _single_unit_transfers(graph, zone):
            result.append(zone)
    return tuple(result)


def _held_by(record, unit, units, flow):
    if record.order_id != unit["order_id"]:
        return False
    if record.unit_id:
        return record.unit_id == unit["unit_id"]
    # Older flow execution rows carried the unit only in their qualified operation.
    if flow and record.operation_id.endswith("/" + unit["unit_id"]):
        return True
    return (unit["unit_kind"] == "primary"
            and sum(u["unit_kind"] == "primary" and u["order_id"] == record.order_id for u in units) == 1)


def _represented_route(graph, unit):
    flow = graph.planning.flow
    if flow:
        return next((u.route for u in flow.units if u.id == unit["unit_id"] and u.order == unit["order_id"]), ())
    order = graph.orders.get(unit["order_id"])
    if not order or order.quantity != 1 or sum(u["order_id"] == order.order_id for u in graph.units) != 1:
        return ()
    process = graph.processes.get(order.process_key)
    return tuple(op.operation_id for op in process.operations) if process else ()


def _position_covered(graph, unit, position, raw_buffers, zones):
    ref = position.get("ref_id")
    flow = graph.planning.flow
    if unit["status"] in ("hold", "scrapped"):
        if position["kind"] == "station":
            return ref in graph.resources
        if position["kind"] == "buffer" and ref in zones:
            row = raw_buffers.get(ref)
            if row is None:
                return True  # Native graph has a typed buffer and a direct physical position.
            if unit["unit_id"] not in row.get("occupants", ()):
                return False
            return any(e["unit_id"] == unit["unit_id"] and position.get("lane_id") in (None, lane["lane_id"])
                       and position.get("position_index") in (None, e["position_index"])
                       for lane in row["lanes"] for e in lane["units"])
    records = [r for r in graph.executions.values() if r.assignment_locked() and _held_by(r, unit, graph.units, flow)]
    if position["kind"] == "station":
        return any(r.resource_id == ref and r.state == "running" and r.actual_starts_at for r in records)
    if position["kind"] != "buffer" or ref not in raw_buffers or ref not in zones:
        return False
    row, zone, uid = raw_buffers[ref], zones[ref], unit["unit_id"]
    if uid not in row.get("occupants", ()):
        return False
    opening = row.get("opening_occupants", row["occupants"])
    declared = zone.opening if graph.planning.flow else zone.initial_occupancy
    if uid in opening and not unit["route"] and opening_marriage(graph, uid, zone.downstream):
        return True
    route = _represented_route(graph, unit)
    if (uid in opening and len(opening) == declared and route and route[0] == zone.downstream
            and zone.upstream not in route and route.count(zone.downstream) == 1):
        return True
    # During a shift an actual upstream completion accounts for a later arrival.
    def at_stage(record, stage):
        return record.operation_id == stage or flow and record.operation_id == stage + "/" + uid
    return (route.count(zone.downstream) == route.count(zone.upstream) == 1 and not any(at_stage(r, zone.downstream) for r in records)
            and any(r.state == "completed" and at_stage(r, zone.upstream)
                    and r.resource_id in row["upstream_ids"] for r in records))


def _buffer_policy(sources, name, kind, policy, fifo, population, flow):
    if kind == "soak_rack":
        sources["buffer_soak_rack"].add(name)
    if not kind and not policy:
        return
    if kind == "fifo_lane" and name in fifo and not policy.get("allow_resequence") and not policy.get("max_swap_window"):
        sources["buffer_fifo_order"].add(name)
        return
    if kind == "fifo_lane" and flow and population == 1 and not policy.get("allow_resequence"):
        return  # A single physical unit cannot overtake another.
    if (kind == "random_access" and policy.get("allow_resequence")
            and policy.get("max_swap_window", 0) >= population):
        return  # Every possible permutation of this shift's units is allowed.
    if policy or kind in ("fifo_lane", "multi_lane"):
        sources["buffer_resequence_policy"].add(name)


def physical_sources(graph, sources):
    flow = graph.planning.flow
    rows = {row["buffer_id"]: row for row in graph.buffers}
    zones = flow.inter_stage_buffers if flow else {b.buffer_id: b for b in graph.planning.inter_stage_buffers}
    running = running_isolated(graph)
    for row in isolation_rows(graph):
        uid = row["unit_id"]
        if row["status"] in ("hold", "scrapped"):
            sources["unit_hold_scrapped"].add(uid)
        elif row["status"] != "normal":
            sources["unit_rework_repair"].add(uid)
        if row["unit_kind"] == "subassembly" or row.get("parent_unit_id"):
            sources["subassembly_routing"].add(uid)
        position = row.get("current_position")
        facts = running.get(uid, set())
        if len(facts) > 1 or facts - graph.resources.keys() or facts and position and (
                position["kind"] != "station" or position["ref_id"] not in facts):
            sources["unmapped_unit_position"].add(uid)
        if position and not _position_covered(graph, row, position, rows, zones):
            sources["unmapped_unit_position"].add(uid)
    for row in graph.assemblies:
        sources["assembly_kitting"].add(row["parent_unit_id"])
        if not row["kitting_ready"]:
            sources["component_shortage"].add(row["parent_unit_id"])
        for link in (row, *row["slots"]):
            if link.get("min_lag_s") or link.get("transfer_lag_s"):
                sources["min_lag"].add(row["parent_unit_id"])
            if link.get("max_wait_s") is not None:
                sources["max_wait_s"].add(row["parent_unit_id"])
    if graph.assemblies:
        sources["assembly_rebinding"].update(dynamic_bindings(graph))
        for failure in binding_failures(graph):
            sources[failure["constraint"]].add(failure["object_id"])
    fifo = {zone.buffer_id for zone in discrete_fifo_buffers(graph)}
    if flow:
        fifo.update(name for name, zone in zones.items() if zone.single_slot_fifo and zone.capacity == 1)
    population = len(flow.units) if flow else sum(order.quantity for order in graph.orders.values())
    marriage = marriage_buffers(graph)
    for name, zone in zones.items():
        if zone.intake_window_s or zone.intake_limit:
            sources["buffer_intake_window"].add(name)
        if name not in marriage:
            _buffer_policy(sources, name, zone.kind, zone.resequence_policy, fifo, population, bool(flow))
    for name, row in rows.items():
        sources["finite_buffer"].add(name)
        if row.get("intake_window_s") or row.get("intake_limit"):
            sources["buffer_intake_window"].add(name)
        if name in marriage:
            sources["assembly_kitting"].add(name)
        else:
            _buffer_policy(sources, name, row["kind"], row.get("resequence_policy", {}), fifo, population, bool(flow))
