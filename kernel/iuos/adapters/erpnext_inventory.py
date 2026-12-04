"""Project submitted industrial documents onto the plant's stock-unit ledger."""

from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

from iuos.domain import MaterialDemand, MaterialSupply, TimePhasedMaterials, sha256_hex
from iuos.domain.plant_time import plant_zone

from ._frappe import FrappeClient
from .http_client import AdapterError, OptimisticLockError


_INACTIVE = {"Stopped", "Closed", "Completed", "On Hold", "Cancelled"}
_HOLDS = ("reserved_qty", "reserved_qty_for_sub_contract", "reserved_qty_for_production_plan",
          "reserved_qty_for_transfer", "reserved_qty_for_material_transfer")


def _number(value):
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise AdapterError("Invalid stock quantity") from exc
    if not amount.is_finite():
        raise AdapterError("Non-finite stock quantity")
    return amount


def _whole(amount):
    if amount != int(amount):
        raise AdapterError(f"Expected whole stock units, received {amount}")
    return int(amount)


def _decimal(row, field):
    return _number(row.get(field) or 0)


def _release(row, anchor, zone):
    raw = row.get("custom_iuos_available_at") or row.get("schedule_datetime") or row.get("schedule_date")
    try:
        at = datetime.fromisoformat(str(raw))
        if not at.tzinfo:
            at = at.replace(tzinfo=plant_zone(zone))
    except ValueError as exc:
        raise AdapterError(f"Invalid expected arrival on {row.get('name')}") from exc
    delta = at.astimezone(UTC) - anchor
    return max(0, -(-delta // timedelta(seconds=1)))


def _arrivals(doc, items, warehouses, anchor, zone):
    if doc.get("docstatus") != 1 or doc.get("status") in _INACTIVE:
        return
    for row in doc.get("items", ()):
        location = row.get("warehouse") or doc.get("set_warehouse")
        if location not in warehouses or row.get("item_code") not in items:
            continue
        remaining = _decimal(row, "qty") - _decimal(row, "received_qty")
        if remaining <= 0:
            continue
        factor = _number(row.get("conversion_factor", 1))
        if factor <= 0:
            raise AdapterError("Invalid purchase stock conversion")
        key = f"{doc['name']}/{row['name']}"
        yield MaterialSupply(key, row["item_code"], _release(row, anchor, zone),
                             _whole(remaining * factor), source_doc=doc["name"], warehouse=location)


def _material_visit(process, reference, *, explicit=False):
    if not reference:
        return None
    if explicit:
        matches = [op for op in process.operations if op.operation_instance_id == reference]
    else:
        matches = [op for op in process.operations if reference in (op.operation_id, op.name, op.operation_instance_id)]
    if len(matches) != 1:
        raise AdapterError(f"Unknown or ambiguous material operation {reference} on {process.process_id}")
    return str(matches[0].operation_instance_id)


def _bom_demand(order, process):
    needs = defaultdict(Decimal)
    for row in process.parameters["component_requirements"]:
        base, qty = _number(row["output_qty"]), _number(row["quantity"])
        if base <= 0 or qty <= 0:
            raise AdapterError(f"Invalid BOM component quantity on {order.process_id}")
        ref = row.get("operation_instance_id") or row["operation_id"]
        visit = _material_visit(process, ref, explicit=bool(row.get("operation_instance_id")))
        needs[visit, row["item"]] += qty * order.quantity / base
    return needs


def _allocation(order, process, doc, sources, wip):
    if (doc.get("docstatus") != 1 or doc.get("status") in _INACTIVE or doc.get("name") != order.order_id
            or doc["bom_no"] != order.process_id or _decimal(doc, "qty") != order.quantity):
        raise OptimisticLockError(f"Work Order changed during material snapshot: {order.order_id}")
    reserved, allocations = defaultdict(Decimal), defaultdict(list)
    steps = {step["idx"]: step for step in doc.get("operations", ())}
    for row in doc.get("required_items", ()):
        item = row["item_code"]
        location = row.get("source_warehouse") or doc.get("source_warehouse")
        if location not in sources:
            raise AdapterError(f"Uncontrolled source warehouse on {order.order_id}: {location}")
        moved = _decimal(row, "transferred_qty")
        issued = _decimal(row, "consumed_qty")
        returned = _decimal(row, "returned_qty")
        if moved < 0 or issued < 0 or returned < 0 or issued < returned:
            raise AdapterError(f"Invalid movement quantity on {order.order_id}")
        # Mirror ERPNext get_reserved_qty_for_production: a skip-transfer WO
        # releases its hold on consumption, other WOs release it on transfer.
        required = _decimal(row, "required_qty")
        left = required - (issued if doc.get("skip_transfer") else moved)
        left = min(left, required - _decimal(row, "subcontracted_qty"))
        produced = any(op.get("finished_good") == item and op["idx"] < (row.get("operation_row_id") or 0)
                       for op in doc.get("operations", ()))
        if not produced:
            reserved[location, item] += max(0, left)
        reserved[location, item, "hard"] += max(0, _decimal(row, "stock_reserved_qty"))
        step = steps.get(row.get("operation_row_id"), {})
        instance = row.get("custom_iuos_operation_instance_id") or step.get("custom_iuos_operation_instance_id")
        operation = instance or step.get("operation") or row.get("operation")
        key = _material_visit(process, operation, explicit=bool(instance)), item
        if moved > issued and doc.get("wip_warehouse") != wip:
            raise AdapterError(f"Uncontrolled WIP warehouse on {order.order_id}")
        # Returned units are included in ERPNext consumed_qty. They no longer
        # satisfy demand. A physically transferred unit must come from WIP.
        consumed = min(required, issued - returned)
        staged = min(required - consumed, max(0, moved - issued))
        allocations[key].append([location, consumed, staged, required - consumed - staged])
    return reserved, allocations


def external_holds(row, reserved):
    location, item = row["warehouse"], row["item_code"]
    production = max(0, _decimal(row, "reserved_qty_for_production"))
    external = max(0, production - reserved[location, item])
    # ERPNext's hard and planning reservation views can describe the same hold.
    held = sum(max(0, _decimal(row, key)) for key in _HOLDS) + external
    hard = _decimal(row, "reserved_stock") - reserved[location, item, "hard"]
    return max(held, hard)


def _balances(bins, reserved):
    free = defaultdict(Decimal)
    for row in bins:
        net = _decimal(row, "actual_qty") - external_holds(row, reserved)
        free[row["warehouse"], row["item_code"]] += max(0, net)
    return free


def _demands(order, needs, allocations, wip, locked):
    # A consolidated WO line may cover several BOM operations. Allocate
    # consumed and transferred units to started operations first, once only.
    for operation, item in sorted(needs, key=lambda key: (order, key[0]) not in locked):
        outstanding = needs[operation, item]
        by_location = defaultdict(Decimal)
        rows = allocations[operation, item] + allocations[None, item]
        for row in rows:
            source = row[0]
            for index, warehouse in ((1, None), (2, wip), (3, source)):
                amount = min(outstanding, row[index])
                row[index] -= amount
                outstanding -= amount
                if warehouse and amount:
                    by_location[warehouse] += amount
        if outstanding:
            # A single known source can cover additional BOM batch demand.
            # Never guess between two warehouses when the WO split is missing.
            candidates = {row[0] for (_, code), lines in allocations.items() if code == item for row in lines}
            if len(candidates) != 1:
                raise AdapterError(f"Missing warehouse allocation for {order}/{operation}/{item}")
            by_location[candidates.pop()] += outstanding
        for location, qty in sorted(by_location.items()):
            yield MaterialDemand(order, operation, item, _whole(qty), warehouse=location)


def _outside_claims(erp, orders, locked, wip, demands):
    """Other stations may have claimed the same WIP before this scoped solve."""
    items = {row.item for row in demands if row.warehouse == wip}
    claims = defaultdict(Decimal)
    if not items:
        return claims
    for oid in sorted({oid for oid, _ in locked} - orders.keys()):
        doc = erp.document("GET", "Work Order", oid)
        if doc["name"] != oid:
            raise AdapterError("Unexpected Work Order identity")
        if doc.get("wip_warehouse") != wip or doc.get("docstatus") != 1 or doc.get("status") in _INACTIVE:
            continue
        steps = {step["idx"]: step["operation"] for step in doc.get("operations", ())}
        for row in doc.get("required_items", ()):
            item = row["item_code"]
            if item not in items:
                continue
            operation = steps.get(row.get("operation_row_id")) or row.get("operation") or steps.get(1)
            if (oid, operation) not in locked:
                continue
            consumed = _decimal(row, "consumed_qty")
            pending = _decimal(row, "required_qty") - consumed + _decimal(row, "returned_qty")
            claims[item] += max(0, min(pending, _decimal(row, "transferred_qty") - consumed))
    return {item: _whole(qty) for item, qty in claims.items() if qty}


def _net_receipts(receipts, wip, claims):
    # Reserve existing issues first, including when a loss requires a later
    # delivery to replenish WIP. They cannot consume a source-warehouse batch.
    outstanding = dict(claims)
    for row in sorted(receipts, key=lambda r: (r.available_s, r.id)):
        if row.warehouse == wip and outstanding.get(row.item):
            covered = min(row.quantity, outstanding[row.item])
            outstanding[row.item] -= covered
            if row.quantity == covered:
                continue
            row = replace(row, quantity=row.quantity - covered)
        yield row


class ERPNextInventoryAdapter:
    def __init__(self, base_url, api_key="", api_secret="", site_host="frontend", *,
                 source_warehouses, wip_warehouse, transport=None):
        self._erp = FrappeClient(base_url, api_key, api_secret, site_host, transport)
        self._sources = frozenset(source_warehouses)
        self._wip = wip_warehouse
        if not self._sources or not wip_warehouse or wip_warehouse in self._sources:
            raise AdapterError("Expected independent source and WIP warehouses")

    def health(self):
        return self._erp.ping()

    def read_versions(self, orders, processes, executions, shift_started_at, plant_timezone):
        return self.read_snapshot(orders, processes, executions, shift_started_at, plant_timezone)[1]

    def _bins(self, items):
        warehouses = self._sources | {self._wip}
        filters = (("warehouse", "in", sorted(warehouses)), ("item_code", "in", sorted(items)))
        rows = self._erp.list("Bin", ("*",), filters)
        return sorted((r for r in rows if r["warehouse"] in warehouses and r["item_code"] in items),
                      key=lambda row: (row["warehouse"], row["item_code"]))

    def _purchases(self, items, anchor, zone):
        filters = (("docstatus", "=", 1), ("status", "not in", sorted(_INACTIVE)))
        rows = self._erp.list("Purchase Order", ("name", "docstatus", "status"), filters)
        names = {r["name"] for r in rows if r.get("docstatus") == 1 and r.get("status") not in _INACTIVE}
        for name in sorted(names):
            doc = self._erp.document("GET", "Purchase Order", name)
            if doc["name"] != name:
                raise AdapterError("Purchase Order identity mismatch")
            yield from _arrivals(doc, items, self._sources | {self._wip}, anchor, zone)

    def read_snapshot(self, orders, processes, executions, shift_started_at, plant_timezone):
        if not orders:
            return TimePhasedMaterials(), {"inventory:stock": sha256_hex(())}
        anchor = datetime.fromisoformat(shift_started_at)
        if anchor.utcoffset() is None or anchor.microsecond:
            raise AdapterError("Inventory requires an offset-aware whole-second shift origin")
        demands, reserved, items = [], defaultdict(Decimal), set()
        locked = {(r.order_id, r.operation_instance_id) for r in executions.values() if r.assignment_locked()}
        plans, movements = {}, {}
        for key, order in sorted(orders.items()):
            process = processes.get(order.process_key)
            if not process or "component_requirements" not in process.parameters:
                raise AdapterError(f"Missing submitted BOM for {key}")
            needs = _bom_demand(order, process)
            if not needs:
                continue
            plans[key] = needs
            items.update(item for _, item in needs)
        if not items:
            return TimePhasedMaterials(), {"inventory:stock": sha256_hex(())}
        bins = self._bins(items)
        for key, needs in plans.items():
            order = orders[key]
            doc = self._erp.document("GET", "Work Order", key)
            own, allocations = _allocation(order, processes[order.process_key], doc, self._sources, self._wip)
            for pair, qty in own.items():
                reserved[pair] += qty
            movements[key] = doc.get("required_items", ())
            demands.extend(_demands(key, needs, allocations, self._wip, locked))
        claims = _outside_claims(self._erp, orders, locked, self._wip, demands)
        receipts = list(self._purchases(items, anchor.astimezone(UTC), plant_timezone))
        if bins != self._bins(items):
            raise OptimisticLockError("Stock changed during purchase snapshot")
        free = _balances(bins, reserved)
        for (location, item), qty in sorted(free.items()):
            if qty > 0:
                receipts.append(MaterialSupply(f"opening/{location}/{item}", item, 0, _whole(qty),
                                               source_doc="Bin", warehouse=location))
        materials = TimePhasedMaterials(tuple(demands), tuple(_net_receipts(receipts, self._wip, claims)))
        return materials, {"inventory:stock": sha256_hex((bins, materials, movements, claims))}
