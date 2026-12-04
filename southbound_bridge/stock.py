"""Map ERPNext stock units once, using source-specific WO rows and physical Bin evidence."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from iuos.adapters.erpnext_inventory import _allocation, _bom_demand, _decimal, _whole, _INACTIVE, external_holds
from iuos.adapters.http_client import AdapterError
from iuos.domain import sha256_hex


def _supply(key, item, warehouse, kind, unit, at, doc, *, hand=0, reserved=0, blocked=0, incoming=0):
    return dict(supply_id=key, item_id=item, warehouse_id=warehouse, warehouse_kind=kind, stock_uom=unit,
                on_hand=hand, reserved=reserved, blocked=blocked, incoming_quantity=incoming, issued_unconsumed=0,
                available=max(0, hand + incoming - reserved - blocked) if kind == "source" else 0,
                available_at=at.isoformat(timespec="seconds"), source_doc=doc)


def _work_orders(port, graph):
    reserved, material_units, jobs = defaultdict(Decimal), {}, {}
    for key, order in sorted(graph.orders.items()):
        spec = graph.processes[order.process_key]
        needs = _bom_demand(order, spec)
        if not needs:
            continue
        doc = port._erp.document("GET", "Work Order", key)
        holds, amounts = _allocation(order, spec, doc, port._sources, port._wip)
        for pair, qty in holds.items():
            reserved[pair] += qty
        for row in doc["required_items"]:
            _record_uom(material_units, row["item_code"], row.get("stock_uom"))
        jobs[key] = needs, amounts
    return reserved, material_units, jobs


def _record_uom(units, item, unit):
    if unit and units.setdefault(item, unit) != unit:
        raise AdapterError(f"Conflicting stock units for {item}")


def _shares(order, needs, allocations, locked):
    result = defaultdict(lambda: [Decimal(0), Decimal(0), Decimal(0)])
    for op, item in sorted(needs, key=lambda pair: ((order, pair[0]) not in locked, pair)):
        left = needs[op, item]
        for row in allocations[op, item] + allocations[None, item]:
            amounts = result[op, item, row[0]]
            for index in range(3):
                take = min(left, row[index + 1])
                amounts[index] += take
                row[index + 1] -= take
                left -= take
        if left:
            sources = {r[0] for (_, code), rows in allocations.items() if code == item for r in rows}
            if len(sources) != 1:
                raise AdapterError(f"Missing warehouse split for {order}/{op}/{item}")
            result[op, item, sources.pop()][2] += left
    return [(op, item, source, *map(_whole, amounts)) for (op, item, source), amounts in result.items() if sum(amounts)]


def _outside_wip(port, scope, items):
    holds = defaultdict(int)
    filters = (("wip_warehouse", "=", port._wip), ("docstatus", "=", 1), ("status", "not in", sorted(_INACTIVE)))
    for row in port._erp.list("Work Order", ["name", "docstatus", "status", "wip_warehouse"], filters):
        if (row["name"] in scope or row.get("wip_warehouse") != port._wip or row["docstatus"] != 1
                or row["status"] in _INACTIVE):
            continue
        doc = port._erp.document("GET", "Work Order", row["name"])
        for line in doc["required_items"]:
            if line["item_code"] in items:
                held = max(0, _decimal(line, "transferred_qty") - _decimal(line, "consumed_qty"))
                holds[line["item_code"]] += _whole(held)
    return holds


def _bins(port, items, quarantine, units, reserved, anchor, outside):
    warehouses = port._sources | {port._wip} | quarantine
    filters = (("warehouse", "in", sorted(warehouses)), ("item_code", "in", sorted(items)))
    wip, rows = {}, []
    for native in port._erp.list("Bin", ("*",), filters):
        wh, item = native["warehouse"], native["item_code"]
        if wh not in warehouses or item not in items:
            continue
        kind = "wip" if wh == port._wip else "quarantine" if wh in quarantine else "source"
        _record_uom(units, item, native.get("stock_uom"))
        if item not in units:
            _record_uom(units, item, port._erp.document("GET", "Item", item)["stock_uom"])
        hand = _whole(_decimal(native, "actual_qty"))
        if hand < 0:
            raise AdapterError(f"Negative physical inventory for {item}/{wh}")
        held = _whole(external_holds(native, reserved))
        blocked = hand if kind == "quarantine" else _whole(_decimal(native, "custom_iuos_blocked_qty"))
        doc = "Bin/" + native["name"]
        row = _supply(doc, item, wh, kind, units[item], anchor, doc, hand=hand, reserved=held, blocked=blocked)
        if kind == "wip":
            if item in wip:
                raise AdapterError(f"Multiple WIP Bins for {item}/{wh}")
            row["reserved"] += outside.get(item, 0)
            wip[item] = row
        rows.append(row)
    return rows, wip


def _demand(order, share, units, wip):
    op, item, source, consumed, staged, pending = share
    gross = consumed + staged + pending
    row = wip.get(item)
    claims = []
    issued = 0
    if staged and row:
        free = max(0, row["on_hand"] - row["reserved"] - row["blocked"] - row["issued_unconsumed"])
        issued = min(staged, free)
        if issued:
            row["issued_unconsumed"] += issued
            claims.append(dict(supply_id=row["supply_id"], quantity=issued))
    return dict(demand_id=sha256_hex([order, op, item, source]), order_id=order, operation_id=op, item_id=item,
                stock_uom=units[item], allowed_warehouse_ids=[source], consumed_quantity=consumed, wip_claims=claims,
                gross_quantity=gross, satisfied_quantity=consumed + issued, quantity=gross-consumed-issued)


def native_stock(port, graph, settings):
    reserved, units, jobs = _work_orders(port, graph)
    items = {item for needs, _ in jobs.values() for _, item in needs}
    anchor = datetime.fromisoformat(graph.planning.shift_started_at)
    quarantine = set(settings.get("quarantine_warehouses", ()))
    if quarantine & (port._sources | {port._wip}):
        raise ValueError("Quarantine warehouse must be separate from source and WIP warehouses")
    if not items:
        return dict(supplies=[], requirements=[])
    outside = _outside_wip(port, graph.orders, items)
    supplies, wip = _bins(port, items, quarantine, units, reserved, anchor, outside)
    for item in items - units.keys():
        _record_uom(units, item, port._erp.document("GET", "Item", item)["stock_uom"])
    for receipt in port._purchases(items, anchor.astimezone(UTC), graph.planning.plant_timezone):
        at = anchor.astimezone(UTC) + timedelta(seconds=receipt.available_s)
        kind = "wip" if receipt.warehouse == port._wip else "source"
        supplies.append(_supply(receipt.id, receipt.item, receipt.warehouse, kind, units[receipt.item],
                                at, receipt.source_doc, incoming=receipt.quantity))
    locked = {(r.order_id, r.operation_instance_id) for r in graph.executions.values() if r.assignment_locked()}
    demands = [_demand(order, share, units, wip) for order, (needs, amounts) in jobs.items()
               for share in _shares(order, needs, amounts, locked)]
    return dict(requirements=demands, supplies=supplies)


def shift_stock(data, plant, cfg):
    if not data["requirements"] and not data["supplies"]:
        return data
    wh, unit = cfg.get("shift_supply_warehouse_id"), cfg.get("shift_stock_uom")
    if not wh or not unit:
        raise ValueError("Shift material ledger requires shift_supply_warehouse_id and shift_stock_uom")
    anchor = datetime.fromisoformat(plant["shift_start"]).astimezone(UTC)
    demands = [dict(demand_id=sha256_hex([r["operation_id"], r["option"], r["item"]]), item_id=r["item"],
                    option_code=r["option"], operation_id=r["operation_id"], stock_uom=unit,
                    allowed_warehouse_ids=[wh], gross_quantity=r["quantity"], satisfied_quantity=0,
                    quantity=r["quantity"]) for r in data["requirements"]]
    supplies = [_supply(r["id"], r["item"], wh, "source", unit, anchor + timedelta(seconds=r["available_s"]),
                        r["source_doc"], incoming=r["quantity"]) for r in data["supplies"]]
    return dict(requirements=demands, supplies=supplies)
