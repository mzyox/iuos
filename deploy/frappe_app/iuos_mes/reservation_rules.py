"""Single complete Work Order line, one source warehouse, one posted physical batch."""

from decimal import Decimal

from .assembly_rules import require, token


FIELDS = {"order_id", "unit_id", "operation_id", "operation_instance_id", "visit_index", "route_version",
          "demand_id", "material_row_id", "material_id", "warehouse_id", "lot_id", "stock_uom", "quantity"}


def whole(value):
    require(type(value) in (int, float, Decimal), "Numeric stock quantity required")
    n = Decimal(str(value))
    require(n.is_finite() and 0 <= n <= 2**53 - 1 and n == n.to_integral_value(), "Inexact stock quantity")
    return int(n)


def lot(value):
    require(set(value) == FIELDS, "Closed reservation identity required")
    for name in FIELDS - {"quantity", "visit_index"}:
        token(value[name])
    for name in ("quantity", "visit_index"):
        require(type(value[name]) is int and whole(value[name]) > 0, "Indivisible reservation quantity required")
    keys = [value[k] for k in ("warehouse_id", "material_id", "lot_id")]
    require(not any("/" in k for k in keys), "Ambiguous stock key")
    return "inventory:" + "/".join(keys)


def unused(doc, *names):
    require(all(whole(doc.get(k) if doc.get(k) is not None else 0) == 0 for k in names),
            "Cannot change transferred, consumed or delivered stock")


def exact(doc, work_order, value):
    require(doc.get("docstatus") == 1 and doc.get("status") == "Reserved" and doc.get("voucher_type") == "Work Order"
            and doc.get("voucher_no") == work_order and doc.get("voucher_detail_no") == value["material_row_id"]
            and doc.get("item_code") == value["material_id"] and doc.get("warehouse") == value["warehouse_id"]
            and doc.get("stock_uom") == value["stock_uom"] and doc.get("has_batch_no") and not doc.get("has_serial_no")
            and not doc.get("from_voucher_type") and doc.get("reservation_based_on") == "Serial and Batch"
            and whole(doc.get("reserved_qty")) == whole(doc.get("voucher_qty")) == value["quantity"]
            and len(doc.get("sb_entries") or []) == 1, "Stock reservation is not an exact Work Order batch")
    entry, = doc.get("sb_entries")
    require(entry.get("batch_no") == value["lot_id"] and entry.get("warehouse") == value["warehouse_id"]
            and not entry.get("serial_no") and whole(entry.get("qty")) == value["quantity"], "Wrong batch or quantity")
    unused(doc, "consumed_qty", "delivered_qty", "transferred_qty")
    unused(entry, "delivered_qty", "transferred_qty", "consumed_qty")
