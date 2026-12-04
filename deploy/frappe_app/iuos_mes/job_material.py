"""Check issued and still-reserved stock against the station's actual work order."""

from decimal import Decimal

import frappe

from .dispatch import conflict
from .report_locks import committed_rows, lock_scope


def _qty(value):
    return Decimal(str(value or 0))


def _bin(item, warehouse):
    # The Bin lock prevents a stock posting from consuming the same balance mid-start.
    rows = frappe.db.sql(
        """SELECT actual_qty, reserved_qty, reserved_qty_for_production, reserved_qty_for_sub_contract,
                  reserved_qty_for_production_plan, reserved_stock
             FROM `tabBin` WHERE warehouse=%s AND item_code=%s FOR UPDATE""", (warehouse, item), as_dict=True)
    return rows[0] if rows else {}


def _balance(row, own=0, hard=0):
    held = sum(max(0, _qty(row.get(key))) for key in (
        "reserved_qty", "reserved_qty_for_sub_contract", "reserved_qty_for_production_plan"))
    held += max(0, _qty(row.get("reserved_qty_for_production")) - own)
    return _qty(row.get("actual_qty")) - max(held, _qty(row.get("reserved_stock")) - hard)


def _allocations(item, source, wip):
    query = """SELECT w.name, w.wip_warehouse, w.skip_transfer, w.custom_iuos_plant_namespace AS plant,
                  COALESCE(NULLIF(i.source_warehouse,''),w.source_warehouse) AS source,
                  i.name AS allocation, i.required_qty, i.transferred_qty, i.consumed_qty,
                  i.returned_qty, i.subcontracted_qty, i.stock_reserved_qty,
                  COALESCE(step.operation, NULLIF(i.operation, ''), first_op.operation) AS operation,
                  EXISTS(SELECT 1 FROM `tabWork Order Operation` prev WHERE prev.parent=w.name
                          AND prev.finished_good=i.item_code AND prev.idx<i.operation_row_id) AS produced,
                  EXISTS(SELECT 1 FROM `tabJob Card` c JOIN `tabJob Card Time Log` t ON t.parent=c.name
                          WHERE c.work_order=w.name AND c.docstatus<2 AND t.parentfield='time_logs'
                            AND t.from_time IS NOT NULL
                            AND c.operation=COALESCE(step.operation,NULLIF(i.operation, ''),first_op.operation)) AS issued
             FROM `tabWork Order` w JOIN `tabWork Order Item` i ON i.parent=w.name
             JOIN `tabWork Order Operation` first_op ON first_op.parent=w.name AND first_op.idx=1
             LEFT JOIN `tabWork Order Operation` step ON step.parent=w.name AND step.idx=i.operation_row_id
            WHERE w.docstatus=1 AND w.status NOT IN ('Stopped', 'Closed', 'Completed', 'Cancelled')
              AND i.item_code=%s AND (COALESCE(NULLIF(i.source_warehouse,''),w.source_warehouse)=%s
                                      OR w.wip_warehouse=%s)"""
    params = (item, source, wip or None)
    rows = {r.allocation: r for r in committed_rows(query, params)}
    for row in frappe.db.sql(query, params, as_dict=True):
        if row.issued and row.allocation in rows:
            rows[row.allocation].issued = True
    return rows.values()


def _ready(doc, item, source, plant, wip, bins):
    rows = _allocations(item, source, wip)
    own = hard = demand = staged_total = Decimal(0)
    matched = False
    for row in rows:
        current = row.name == doc.work_order and row.operation == doc.operation
        same_source = row.source == source
        matched |= current and same_source
        if current and row.wip_warehouse != wip:
            conflict("Work-in-progress warehouse changed. Refresh the Work Order.")
        if not same_source and not (current or row.issued):
            continue
        required = _qty(row.required_qty)
        transferred = _qty(row.transferred_qty)
        consumed = _qty(row.consumed_qty)
        returned = _qty(row.returned_qty)
        if min(transferred, consumed, returned, consumed - returned) < 0:
            conflict("Inconsistent Work Order material movements.")
        if same_source and (row.plant == plant or row.issued):
            # Release an issued reservation only when accounting for that issue below.
            hold = required - (consumed if row.skip_transfer else transferred)
            if not row.produced:
                own += max(0, min(hold, required - _qty(row.subcontracted_qty)))
            hard += max(0, _qty(row.stock_reserved_qty))
        if current or row.issued:
            pending = max(0, required - consumed + returned)
            staged = min(pending, max(0, transferred - consumed))
            if staged and not row.wip_warehouse:
                conflict("Missing work-in-progress warehouse.")
            # A transferred unit is tied to this WIP even when the issue
            # originated in a different warehouse. Count each allocation once.
            if row.wip_warehouse == wip:
                staged_total += staged
            if same_source:
                demand += pending - staged
    if not matched:
        conflict("No active requirement for this work order and material.")
    if demand and demand > _balance(bins[source, item], own, hard):
        conflict(f"Insufficient uncommitted stock for {item} in {source}.")
    if staged_total and _balance(bins[wip, item]) < staged_total:
        conflict(f"Missing transferred work-in-progress stock for {item}.")


def lock_materials(doc, order):
    steps = {row.idx: row.operation for row in order.operations}
    materials = {(row.item_code, row.source_warehouse or order.source_warehouse)
                 for row in order.required_items
                 if steps.get(row.operation_row_id, row.operation or steps[1]) == doc.operation}
    if any(not warehouse for _, warehouse in materials):
        conflict("The work order requires a source warehouse.")
    # Serialize only competing (warehouse, item) pairs before any fresh
    # allocation read, including first starts from distinct source warehouses.
    scopes = {(warehouse, item) for item, warehouse in materials}
    if order.get("wip_warehouse"):
        scopes.update((order.wip_warehouse, item) for item, _ in materials)
    ordered = sorted(scopes)
    for warehouse, item in ordered:
        lock_scope(warehouse, "job_item", item)
    return sorted(materials), ordered


def check_materials(doc, order):
    materials, scopes = lock_materials(doc, order)
    # Stock Entry takes Bin locks but does not use the reporting scope table.
    # Read transfer quantities only after the corresponding balances are pinned.
    bins = {(w, item): _bin(item, w) for w, item in scopes}
    for item, warehouse in materials:
        _ready(doc, item, warehouse, order.custom_iuos_plant_namespace, order.wip_warehouse, bins)
