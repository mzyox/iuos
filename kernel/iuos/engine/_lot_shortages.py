"""Conservative material-only proofs using latest issue bounds and physical receipt compatibility."""

from collections import defaultdict

from iuos.domain.flow_instances import flow_key
from iuos.domain.instances import instance_key
from ._execution_windows import shift_anchor, shift_second
from ._flow_lots import flow_issues, flow_stock
from ._lot_model import match_receipts


def needs_lot_diagnosis(scene):
    materials = scene.get("materials", {})
    if scene.get("isolated_material_visits") or sum(line["stage"] == scene["stages"][-1] for line in scene["lines"].values()) > 1:
        return True
    return (any(r.get("order_id") or r.get("consume_at", "start") == "end" or r.get("allowed_warehouse_ids")
                for r in materials.get("requirements", ())) or
            any(s.get("order_id") or s.get("operation_id") or s.get("warehouse_id") for s in materials.get("supplies", ())))


def lot_shortages(issues, lots):
    by_item = defaultdict(list)
    for issue in issues:
        if issue.instant >= 0:
            by_item[issue.item].append(issue)
    result = []
    for item, group in sorted(by_item.items()):
        receipts = [s for s in lots if s.item == item]
        fulfilled = match_receipts(group, receipts, [d.instant for d in group])
        required = sum(d.quantity for d in group)
        available = sum(q for _, _, q in fulfilled)
        if available == required:
            continue
        cutoff = max(d.instant for d in group)
        future = sorted((s for s in receipts if s.available_s > cutoff and any(s.matches(d) for d in group)),
                        key=lambda s: (s.available_s, s.id))
        next_lot = None
        if future:
            lot = future[0]
            next_lot = dict(id=lot.id, available_s=lot.available_s, quantity=lot.quantity, source_doc=lot.source_doc)
            if lot.available_at:
                next_lot["available_at"] = lot.available_at
        result.append(dict(item=item, orders=sorted({d.order_id for d in group}), units=sorted({d.unit_id for d in group if d.unit_id}),
                           latest_consume_s=cutoff, required_qty=required, available_qty=available,
                           shortage_qty=required - available, next_supply=next_lot))
    return result


def flow_shortages(scene, horizon, executions):
    rows, lots = flow_stock(scene)
    if not rows:
        return []
    stage = scene["stages"][-1]
    cycle = min(line["cycle_s"] for line in scene["lines"].values() if line["stage"] == stage)
    deadlines = {o["id"]: min(horizon, o["due_s"]) for o in scene["orders"]}
    times = {flow_key(u, stage): (deadlines[u["order"]] - cycle, deadlines[u["order"]]) for u in scene["units"] if stage in u["route"]}
    origin = shift_anchor(scene)
    for row in executions:
        key = instance_key(row)
        if key in times and row.assignment_locked():
            begin = shift_second(row.actual_starts_at, origin)
            end = shift_second(row.actual_ends_at, origin) if row.actual_ends_at else deadlines[row.order_id]
            times[key] = begin, end
    return lot_shortages(flow_issues(scene, rows, times), lots)
