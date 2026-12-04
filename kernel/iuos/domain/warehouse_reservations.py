"""Determine which physical lot assignments still need external WMS confirmation."""

from collections import defaultdict
from dataclasses import dataclass

from .canonical import sha256_hex
from .confirmed_claims import unmatched


@dataclass(frozen=True, slots=True)
class _Lot:
    warehouse: str
    item: str
    arrival: int
    order: str | None
    operation: str | None
    lock_required: bool


def _stock(planning):
    flow = planning.flow
    if flow:
        stock = flow.time_phased_materials
        if not stock:
            return {}, {}
        needs = {(r.get("demand_id") or "demand-" + sha256_hex(r)):
                 (set(r.get("allowed_warehouse_ids", ("",))), r.get("requires_warehouse_lock", False))
                 for r in stock.requirements}
        lots = {s["id"]: _Lot(s.get("warehouse_id", ""), s.get("item_id", s["item"]), s["available_s"],
                              s.get("order_id"), s.get("operation_id"), s.get("requires_warehouse_lock", False))
                for s in stock.supplies if s["quantity"] > 0}
    else:
        stock = planning.time_phased_materials
        needs = {(r.demand_id or "demand-" + sha256_hex(r)):
                 (set(r.allowed_warehouse_ids or (r.warehouse,)), r.requires_warehouse_lock) for r in stock.requirements}
        lots = {s.id: _Lot(s.warehouse_id or s.warehouse, s.item, s.available_s, s.order_id,
                           s.operation_id, s.requires_warehouse_lock) for s in stock.supplies if s.quantity > 0}
    return needs, lots


def _eligible(row, lot, warehouses):
    return (lot.item == row["item_id"] and lot.arrival <= row["consume_s"] and lot.warehouse in warehouses
            and (not lot.order or lot.order == row["order_id"])
            and (not lot.operation or lot.operation == row["operation_id"]))


def reservation_actions(graph, allocations):
    """Group unresolved claims by item, retaining exact unit, lot and quantity for the WMS."""
    if not allocations:
        return ()
    needs, lots = _stock(graph.planning)
    by_item = defaultdict(list)
    for row in allocations:
        by_item[row["item_id"]].append(row)
    actions = []
    for item, rows in sorted(by_item.items()):
        unresolved = unmatched(graph, _unreserved(rows, needs, lots))
        if unresolved:
            actions.append(dict(kind="warehouse_lot_reservation", item_id=item, allocations=tuple(unresolved)))
    return tuple(actions)


def _unreserved(rows, needs, lots):
    groups = defaultdict(list)
    for row in rows:
        key = (row["demand_id"], row["order_id"], row["unit_id"], row.get("operation_instance_id", row["operation_id"]))
        groups[key].append(row)
    eligible = {}
    competitors = defaultdict(set)
    pending = set()
    for key, claims in groups.items():
        row = claims[0]
        warehouses, lock = needs.get(key[0], ({r["warehouse_id"] for r in claims}, False))
        eligible[key] = {sid for sid, lot in lots.items() if _eligible(row, lot, warehouses)}
        for sid in eligible[key]:
            competitors[sid].add(key)
        if lock or any(lots[r["supply_id"]].lock_required for r in claims):
            pending.add(key)
    confirmed = {sid for sid, claimants in competitors.items() if (lots[sid].order or lots[sid].operation) and
                 len({(groups[k][0]["order_id"], groups[k][0]["operation_id"]) for k in claimants}) == 1}
    contested = _contested_lots(eligible, competitors, lots)
    for key, claims in groups.items():
        if all(r["supply_id"] in confirmed for r in claims):
            continue
        if len({r["warehouse_id"] for r in claims}) > 1 or eligible[key] & contested:
            pending.add(key)
    return [r for key in sorted(pending) for r in sorted(groups[key], key=lambda r: r["supply_id"])]


def _contested_lots(eligible, competitors, lots):
    contested = set()
    for sid, claimants in competitors.items():
        if len(claimants) < 2:
            continue
        alternatives = set().union(*(eligible[k] for k in claimants))
        warehouses = {lots[s].warehouse for s in alternatives}
        # Two lots at one location are interchangeable only when their reservation scopes allow it.
        # If privileged consumers can also draw from the shared lot, pin its unresolved claims.
        narrower = any((lots[s].order or lots[s].operation) and not claimants <= competitors[s] for s in alternatives)
        if len(warehouses) > 1 or narrower:
            contested.add(sid)
    return contested
