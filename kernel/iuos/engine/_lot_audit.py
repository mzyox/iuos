"""Audit actual allocation quantities against individual receipts and dated demand instances."""

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from json import dumps

from iuos.domain import sha256_hex

from ._material_ledger import ledger


@dataclass(frozen=True)
class Issue:
    demand_id: str
    order: str
    operation: str
    instance: str
    unit: str
    item: str
    warehouses: tuple
    quantity: int
    consume_at: str
    second: int
    state: str
    label: str

    @property
    def key(self):
        return self.demand_id, self.order, self.instance


@dataclass(frozen=True)
class Receipt:
    sid: str
    item: str
    warehouse: str
    quantity: int
    second: int
    order: str
    operation: str
    source: str


def _key(row, facts):
    key = tuple(row.get(field) for field in ("demand_id", "order_id", "operation_instance_id"))
    if "operation_instance_id" in row:
        return key
    matches = [d.key for d in facts.values() if d.key[:2] == key[:2] and
               (d.operation, d.unit) == (row.get("operation_id"), row.get("unit_id"))]
    return matches[0] if len(matches) == 1 else key


def witness_signature(rows):
    if not isinstance(rows, (list, tuple)):
        return None
    return sorted(sha256_hex({k: v for k, v in row.items() if k != "operation_instance_id"})
                  if isinstance(row, Mapping) else "" for row in rows)


def lot_checks(issues, supplies, rows, z3=None):
    """Bind the submitted witness to source facts and test integer conservation per demand and lot."""
    facts = {issue.key: issue for issue in issues}
    lots = {lot.sid: lot for lot in supplies}
    claimed, received, seen = Counter(), Counter(), set()
    if not isinstance(rows, (list, tuple)):
        yield False, dict(reason="material_lot_allocations must be an array")
        return
    yield len(facts) == len(issues) and len(lots) == len(supplies), dict(reason="duplicate demand or supply identity")
    for row in rows:
        if not isinstance(row, Mapping) or not all(isinstance(v, str) for v in (*_key(row, facts), row.get("supply_id"))):
            yield False, dict(reason="invalid material allocation identity")
            continue
        key, sid = _key(row, facts), row["supply_id"]
        issue, lot = facts.get(key), lots.get(sid)
        info = dict(demand_id=key[0], order_id=key[1], operation_instance_id=key[2], supply_id=sid)
        qty = row.get("allocated_quantity")
        if not issue or not lot or type(qty) is not int or qty <= 0 or (key, sid) in seen:
            yield False, dict(**info, reason="unknown, nonpositive or duplicate lot claim")
            continue
        seen.add((key, sid))
        claimed[key] += qty
        received[sid] += qty
        fields = (row.get("item_id"), row.get("warehouse_id"), row.get("operation_id"), row.get("unit_id"), row.get("consume_at"))
        expected = (issue.item, lot.warehouse, issue.operation, issue.unit, issue.consume_at)
        yield fields == expected, dict(**info, reason="lot claim metadata differs from source")
        eligible = (lot.item == issue.item and lot.warehouse in issue.warehouses and lot.order in ("", None, issue.order)
                    and lot.operation in ("", None, issue.operation))
        yield eligible, dict(**info, reason="incompatible warehouse, item or earmark")
        yield type(row.get("consume_s")) is int and row["consume_s"] == issue.second, dict(**info, reason="incorrect consumption instant")
        yield lot.second <= issue.second, dict(**info, reason="lot has not arrived", available_s=lot.second)
    for key, issue in facts.items():
        amount = z3.IntVal(claimed[key]) if z3 is not None else claimed[key]
        yield amount == issue.quantity, dict(demand_id=key[0], instance=key[2], required=issue.quantity, allocated=claimed[key])
    for sid, lot in lots.items():
        yield (type(lot.quantity) is int and lot.quantity > 0 and type(lot.second) is int), dict(supply_id=sid, reason="invalid receipt")
        amount = z3.IntVal(received[sid]) if z3 is not None else received[sid]
        yield amount <= lot.quantity, dict(supply_id=sid, available=lot.quantity, allocated=received[sid])


def balances(issues, supplies, rows, horizon, cutoff, violations):
    """Report actual receipt and issue instants even when the claimed timestamp was forged."""
    by_warehouse = defaultdict(Counter)
    facts = {issue.key: issue for issue in issues}
    for row in rows if isinstance(rows, (list, tuple)) else ():
        if isinstance(row, Mapping) and type(row.get("allocated_quantity")) is int and all(
                isinstance(v, str) for v in (*_key(row, facts), row.get("warehouse_id"))):
            by_warehouse[_key(row, facts)][row["warehouse_id"]] += row["allocated_quantity"]
    timelines = defaultdict(list)
    for lot in supplies:
        timeline = timelines[lot.item, lot.warehouse]
        if not horizon or lot.second <= horizon:
            timeline.append((lot.second, 0, lot.quantity, lot.sid, lot.source, ""))
    for issue in issues:
        quantities = by_warehouse[issue.key] if len(issue.warehouses) != 1 else {issue.warehouses[0]: issue.quantity}
        rank = 2 if issue.state == "scheduled" else 1
        for warehouse, qty in quantities.items():
            timelines[issue.item, warehouse].append((issue.second, rank, -qty, issue.label, issue.order, issue.state))
    report = {}
    counts = Counter(item for item, _ in timelines)
    for (item, warehouse), timeline in sorted(timelines.items()):
        name = dumps((item, warehouse), ensure_ascii=False) if counts[item] > 1 else item
        summary = report[name] = ledger(item, timeline, cutoff, violations)
        if warehouse:
            summary.update(item=item, warehouse=warehouse)
    return report
