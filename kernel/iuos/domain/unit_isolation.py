"""Physical unit status, occupied slots, and demand evidence in a frozen graph."""

from collections import defaultdict
from .rework import REPAIR_STATES


def isolation_mismatches(graph):
    flow = graph.planning.flow
    if flow is None:
        return ()
    physical = {r["unit_id"]: r for r in graph.units}
    typed = {u.id: u for u in flow.units}
    affected = {r["order_id"] for r in graph.units if r["status"] != "normal"}
    affected.update(u.order for u in flow.units if getattr(u, "status", "normal") != "normal")
    if not affected:
        return ()
    missing = set()
    for record in flow.orders:
        if record["id"] in affected and (record["id"] not in graph.orders or
                                         record["quantity"] != graph.orders[record["id"]].quantity):
            missing.add(record["id"])
    if not physical:
        return tuple(sorted(missing))
    for uid in physical.keys() | typed.keys():
        row, unit = physical.get(uid), typed.get(uid)
        if (not row or row["order_id"] not in affected) and (not unit or unit.order not in affected):
            continue
        if row is None or unit is None or row["order_id"] != unit.order:
            missing.add(uid)
            continue
        # Legacy native sources can add physical evidence to a status-free shift template.
        if graph.snapshot_id is None and unit.status == "normal" and not unit.current_position:
            continue
        if (row["status"] != unit.status or row.get("current_position") != unit.current_position):
            missing.add(uid)
    return tuple(sorted(missing))


def isolation_rows(graph):
    if graph.units:
        return graph.units
    flow = graph.planning.flow
    if not flow:
        return ()
    return tuple(dict(unit_id=u.id, order_id=u.order, status=getattr(u, "status", "normal"),
                      current_position=getattr(u, "current_position", None), unit_kind="primary", route=u.route)
                 for u in flow.units)


def held_slots(graph, kind):
    """Map each permanently occupied location to unique physical units."""
    slots = defaultdict(set)
    for row in isolation_rows(graph):
        pos = row.get("current_position") or {}
        if pos.get("kind") == kind and row["status"] in ("hold", "scrapped"):
            slots[pos["ref_id"]].add(row["unit_id"])
    if kind == "station":
        for uid, resources in running_isolated(graph).items():
            for rid in resources:
                slots[rid].add(uid)
    return {ref: tuple(sorted(ids)) for ref, ids in slots.items()}


def running_isolated(graph):
    rows = isolation_rows(graph)
    inactive = {u["unit_id"]: u for u in rows if u["status"] in ("hold", "scrapped")}
    result = defaultdict(set)
    if not inactive:
        return result
    per_order = defaultdict(list)
    for u in rows:
        if u["unit_kind"] == "primary":
            per_order[u["order_id"]].append(u["unit_id"])
    for r in (*graph.executions.values(), *graph.shared_executions):
        if r.state != "running" or not r.actual_starts_at or not r.resource_id:
            continue
        group = per_order[r.order_id]
        uid = r.unit_id
        if not uid:
            choices = [key for key in group if r.operation_id.endswith("/" + key)] if graph.planning.flow else group
            uid = choices[0] if len(choices) == 1 else ""
        if uid in inactive and r.order_id == inactive[uid]["order_id"]:
            result[uid].add(r.resource_id)
    return result


def scrap_shortfalls(graph, order_ids=None):
    quantities = {oid: order.quantity for oid, order in graph.orders.items() if order_ids is None or oid in order_ids}
    return demand_shortfalls(quantities, isolation_rows(graph))


def demand_shortfalls(quantities, units):
    by_order = defaultdict(lambda: defaultdict(set))
    for unit in units:
        if unit.get("unit_kind", "primary") == "primary":
            by_order[unit["order_id"]][unit["status"]].add(unit["unit_id"])
    rows = []
    for oid, quantity in sorted(quantities.items()):
        counts = by_order[oid]
        usable = len(counts["normal"]) + sum(len(counts[s]) for s in REPAIR_STATES)
        if counts["scrapped"] and usable < quantity:
            rows.append(dict(constraint="order_shortfall", object_id=oid, order_id=oid, required=quantity,
                             normal=len(counts["normal"]), missing=quantity-usable,
                             scrapped_units=sorted(counts["scrapped"]), held_units=sorted(counts["hold"])))
    return tuple(rows)


def all_deferred(graph, orders):
    """Every scoped order has documented primary units, all held, with no active work."""
    if not orders or not set(orders) <= graph.orders.keys():
        return False
    rows = [u for u in isolation_rows(graph) if u["order_id"] in orders and u.get("unit_kind", "primary") == "primary"]
    return {u["order_id"] for u in rows} == set(orders) and all(u["status"] == "hold" for u in rows)


def isolated_work(graph):
    """Resolve physical ownership on both current records and unambiguous legacy first visits."""
    units = isolation_rows(graph)
    inactive = {u["unit_id"] for u in units if u["status"] in ("hold", "scrapped")}
    primary = defaultdict(list)
    for u in units:
        if u["unit_kind"] == "primary":
            primary[u["order_id"]].append(u["unit_id"])

    def owns(row):
        if row.unit_id or not inactive:
            return row.unit_id in inactive
        group = primary[row.order_id]
        if graph.planning.flow:
            return any(uid in inactive and row.operation_id.endswith("/" + uid) for uid in group)
        return len(group) == 1 and group[0] in inactive

    return owns


def unbound_isolated_records(graph):
    rows = isolation_rows(graph)
    affected = {u["order_id"] for u in rows if u["status"] in ("hold", "scrapped")}
    if not affected:
        return ()
    owners = {u["unit_id"]: u["order_id"] for u in rows}
    return tuple(sorted({f"{r.order_id}/{r.operation_instance_id}: unit {r.unit_id} has no matching owner"
                         for r in (*graph.schedules.values(), *graph.executions.values(), *graph.shared_executions)
                         if r.unit_id and (r.order_id in affected or owners.get(r.unit_id) in affected)
                         and owners.get(r.unit_id) != r.order_id}))
