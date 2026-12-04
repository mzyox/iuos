"""Project ERP-confirmed opening stock and MES transitions onto live flow buffers."""

from datetime import datetime

from iuos.domain import sha256_hex


def _event(plant, source, stamp, kind, buffer, order, unit, op, quantity):
    return dict(plant_namespace=plant, event_id=sha256_hex([plant, source, kind, buffer, unit]), occurred_at=stamp,
                kind=kind, buffer_id=buffer, order_id=order, unit_id=unit, operation_id=op, completed_quantity=quantity)


def update_flow_buffers(view):
    plant = view["plant"]["plant_namespace"]
    anchor = view["plant"]["shift_start"]
    opening = datetime.fromisoformat(anchor)
    units = {unit["unit_id"]: unit for unit in view["units"]}
    roles = {r["resource_id"]: r["role"] for r in view["resources"]}
    events = []
    for buf in view["buffers"]:
        bid = buf["buffer_id"]
        up = {roles[r] for r in buf["upstream_ids"]}
        down = {roles[r] for r in buf["downstream_ids"]}
        present = set(buf["occupants"])
        buf["opening_occupants"] = sorted(present)
        for uid in sorted(present):
            unit = units[uid]
            opening_event = _event(plant, "ERPNext-opening-" + anchor, anchor, "buffer_enter", bid, unit["order_id"],
                                   uid, unit["route"][0], 0)
            events.append(dict(opening_event, evidence_kind="logical_projection"))
        changes = []
        for row in view["executions"]:
            op, uid = row["operation_id"], row.get("unit_id")
            if uid not in units:
                continue
            for stages, field, kind in ((up, "actual_ends_at", "buffer_enter"),
                                        (down, "actual_starts_at", "buffer_exit")):
                at = row.get(field)
                if op not in stages or not at or datetime.fromisoformat(at) < opening:
                    continue
                completed = row["completed_quantity"] if kind == "buffer_enter" else 0
                event = _event(plant, row["execution_id"], at, kind, bid, row["order_id"], uid, op, completed)
                changes.append({**event, **{k: row[k] for k in ("operation_instance_id", "visit_index", "route_version") if k in row}})
        changes.sort(key=lambda e: (datetime.fromisoformat(e["occurred_at"]), e["kind"], e["event_id"]))
        for event in changes:
            if event["kind"] == "buffer_enter":
                present.add(event["unit_id"])
            else:
                present.discard(event["unit_id"])
        buf.update(occupants=sorted(present), occupancy=len(present))
        events.extend(changes)
    view["buffer_events"] = events
