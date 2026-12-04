"""Forward simulation evidence for quarantined units and the normal units admitted to an order."""
from collections import defaultdict


def routable_units(snapshot):
    """Use the remaining physical visits, including a running rework visit, as route evidence."""
    finished = {(r.get("unit_id"), r["operation_id"]) for r in snapshot.get("executions", ())
                if r["state"] == "completed" and r.get("actual_ends_at")}
    stages = snapshot.get("_definitions", {})
    eligible = set()
    for unit in snapshot["units"]:
        uid = unit["unit_id"]
        if unit["status"] == "normal":
            eligible.add(uid)
        elif unit["status"] in ("repair", "rework"):
            route = unit["route"]
            repeated = len({stages.get(ref, ref) for ref in route}) < len(route)
            declared = unit.get("operation_instances") or unit.get("_declared_instance_route") or repeated
            if declared and any((uid, ref) not in finished for ref in route):
                eligible.add(uid)
    return eligible


def admitted_units(snapshot, allocations, eligible):
    groups = defaultdict(list)
    for unit in snapshot["units"]:
        if unit.get("unit_kind", "primary") == "primary":
            groups[unit["order_id"]].append(unit)
    actuals = {r.get("unit_id") for r in snapshot.get("executions", ()) if r.get("actual_starts_at")}
    completed = defaultdict(set)
    for row in snapshot.get("executions", ()):
        if row["state"] == "completed" and row.get("actual_ends_at"):
            completed[row.get("unit_id")].add(row["operation_id"])
    allocated = {r.get("unit_id") for r in allocations if r["operation_id"] not in completed[r.get("unit_id")]}
    spare, warnings = set(), []
    for order in snapshot.get("orders", ()):
        rows = groups[order["order_id"]]
        statuses = {u.get("status", "normal") for u in rows}
        if not statuses.intersection(("scrapped", "hold")):
            continue
        normal = [u["unit_id"] for u in rows if u["unit_id"] in eligible]
        demand = order.get("quantity", len(rows))
        if "scrapped" in statuses and len(normal) < demand:
            warnings.append(dict(rule="order_shortfall", order_id=order["order_id"], required=demand,
                                 normal=len(normal), missing=demand-len(normal),
                                 scrapped_units=sorted(u["unit_id"] for u in rows if u["status"] == "scrapped")))
        finished = {u["unit_id"] for u in rows if u["route"] and set(u["route"]) <= completed[u["unit_id"]]}
        normal.sort(key=lambda uid: (uid not in finished, uid not in allocated, uid not in actuals, uid))
        # Track loads every MES fact separately. Only unstarted work is deferred.
        spare.update(normal[demand:])
    return spare, warnings


def isolation_violations(track):
    rows = list(track.disposition_warnings)
    for unit in track.units.values():
        if unit["status"] in ("rework", "repair") and unit["unit_id"] not in track.routable:
            rows.append(dict(rule="unit_rework_repair", unit_id=unit["unit_id"], status=unit["status"],
                             disposition="EXPLICIT_REJECT", reason="missing_rework_route"))
    full = {rid for rid, amount in track.held_capacity.items() if amount >= track.resources[rid]["capacity"]}
    for task in track.pending.values():
        if task.choices and all(full.intersection(group) for group in task.choices):
            blocked = sorted({rid for group in task.choices for rid in group if rid in full})
            rows.append(dict(rule="held_station_capacity", unit_id=task.unit["unit_id"], resource_ids=blocked,
                             occupied_by=sorted(uid for uid, (group, _) in track.held.items() if set(group).intersection(blocked))))
    occupied = defaultdict(set)
    for uid, unit in track.units.items():
        if unit["status"] in ("hold", "scrapped") and (zone := track.buffers.location(uid)):
            occupied[zone].add(uid)
    for bid, ids in occupied.items():
        if len(ids) >= track.buffers.zones[bid].capacity and any(occ.buffer_id == bid for occ in track.active.values()):
            rows.append(dict(rule="held_buffer_capacity", buffer_id=bid, occupied_by=sorted(ids)))
    return rows
