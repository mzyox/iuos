"""ERPNext v16 physical Work Order and SRE checks. Never select a substitute lot."""

import frappe
from frappe.utils import getdate, now_datetime
from erpnext.stock.doctype.batch.batch import get_batch_qty
from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import get_available_qty_to_reserve

from .assembly_rules import digest, require
from .assembly_store import actual, order_revision, permitted
from .reservation_rules import exact, lot, unused, whole
from .report_locks import lock_scope


SRE = "Stock Reservation Entry"


def _doc(doctype, name, lock):
    doc = frappe.get_doc(doctype, name, for_update=lock)
    permitted(doc, "read")
    require(doc.name == name, "Native document identity changed")
    return doc


def _owner(plant, row, lock):
    v = row["value"]
    visit = dict(v, sales_order=row["sales_order"], segment_id="")
    if lock:
        lock_scope(plant, "unit", v["unit_id"])
        lock_scope(plant, "material", v["material_id"])
        lock_scope(v["warehouse_id"], "job_item", v["material_id"])
    order = order_revision(plant, visit, lock)
    wo = _doc("Work Order", row["work_order"], lock)
    if lock:
        permitted(wo, "write")
    so = _doc("Sales Order", row["sales_order"], lock)
    line, = [r for r in so.get("items") if r.get("custom_iuos_vehicle_id") == v["unit_id"]]
    require(wo.docstatus == 1 and wo.status in ("Not Started", "Stock Reserved", "Stock Partially Reserved")
            and wo.reserve_stock and not wo.skip_transfer and wo.sales_order == so.name and wo.company == so.company
            and wo.sales_order_item == line.name and wo.production_item == line.item_code and whole(wo.qty) == 1
            and not wo.get("actual_start_date") and not actual(plant, visit, lock), "Ineligible or started Work Order")
    require(not wo.get("custom_iuos_plant_namespace") or wo.custom_iuos_plant_namespace == plant,
            "Foreign Work Order plant")
    unused(wo, "produced_qty", "material_transferred_for_manufacturing", "process_loss_qty")
    raw, = [r for r in wo.required_items if r.name == v["material_row_id"]]
    require(raw.item_code == v["material_id"] and raw.source_warehouse == v["warehouse_id"]
            and raw.stock_uom == v["stock_uom"] and whole(raw.required_qty) == v["quantity"]
            and (not raw.get("operation") or raw.operation == v["operation_id"]),
            "Unexpected Work Order raw material")
    unused(raw, "transferred_qty", "consumed_qty", "returned_qty")
    return order, wo, raw


def _stock(v, wo, lock):
    item = _doc("Item", v["material_id"], lock)
    wh = _doc("Warehouse", v["warehouse_id"], lock)
    batch = _doc("Batch", v["lot_id"], lock)
    require(not wh.disabled and not wh.is_group and wh.company == wo.company and not item.disabled
            and item.is_stock_item and item.has_batch_no and not item.has_serial_no and item.stock_uom == v["stock_uom"]
            and batch.item == item.name and not batch.disabled
            and (not batch.expiry_date or getdate(batch.expiry_date) >= getdate())
            and (not batch.manufacturing_date or getdate(batch.manufacturing_date) <= getdate()),
            "Unavailable batch, stock item or source warehouse")
    query = "SELECT name, modified FROM `tabBin` WHERE item_code=%s AND warehouse=%s"
    bin_row, = frappe.db.sql(query + (" FOR UPDATE" if lock else ""), (item.name, wh.name))
    args = dict(item_code=item.name, warehouse=wh.name, batch_no=batch.name, posting_datetime=now_datetime())
    posted = whole(get_batch_qty(**args, ignore_reserved_stock=True))
    free = whole(get_batch_qty(**args))
    require(posted == v["quantity"] and free <= posted, "Only one entire posted batch can be reserved")
    levels = dict(on_hand=posted, available=free, reserved=posted-free, blocked=0)
    return levels, [str(doc.modified) for doc in (item, wh, batch)] + [bin_row[0], str(bin_row[1])]


def _active(v, wo, raw, levels, lock):
    query = """SELECT name FROM `tabStock Reservation Entry`
               WHERE docstatus=1 AND voucher_type='Work Order' AND voucher_no=%s AND voucher_detail_no=%s"""
    names = frappe.db.sql(query + (" FOR UPDATE" if lock else ""), (wo.name, raw.name))
    require(len(names) <= 1, "Split Work Order reservation")
    require(whole(raw.stock_reserved_qty or 0) == levels["reserved"] == (v["quantity"] if names else 0),
            "Ambiguous or competing batch reservation")
    if names:
        doc = _doc(SRE, names[0][0], lock)
        exact(doc, wo.name, v)
        require(doc.company == wo.company, "Wrong company on reservation")
        return doc


def inspect(plant, row, lock=False):
    require(frappe.db.get_single_value("Stock Settings", "enable_stock_reservation"), "Stock reservation disabled")
    v = row["value"]
    order, wo, raw = _owner(plant, row, lock)
    levels, stamps = _stock(v, wo, lock)
    doc = _active(v, wo, raw, levels, lock)
    require(not row["active_key"] or doc, "Claimed native reservation disappeared")
    evidence = [doc.name, str(doc.modified), doc.sb_entries[0].name, str(doc.sb_entries[0].modified)] if doc else []
    version = digest([plant, row, wo.status, str(wo.modified), str(raw.modified), levels, stamps, evidence])
    return {"order:" + v["order_id"]: order, lot(v): version}, levels, doc, wo


def change(wo, v, existing=None):
    if existing is None:
        available = whole(get_available_qty_to_reserve(v["material_id"], v["warehouse_id"], v["lot_id"]))
        require(available == v["quantity"], "Batch availability changed")
        doc = frappe.get_doc(dict(doctype=SRE, voucher_type="Work Order", voucher_no=wo.name,
                             voucher_detail_no=v["material_row_id"], company=wo.company, project=wo.project,
                             item_code=v["material_id"], warehouse=v["warehouse_id"], stock_uom=v["stock_uom"],
                             available_qty=available, voucher_qty=v["quantity"], reserved_qty=v["quantity"],
                             has_batch_no=1, has_serial_no=0, reservation_based_on="Serial and Batch",
                             sb_entries=[dict(batch_no=v["lot_id"], qty=v["quantity"], warehouse=v["warehouse_id"])]))
        doc.insert()
        doc.submit()
    else:
        doc = existing
        permitted(doc, "cancel")
        doc.cancel()
        require(_doc(SRE, doc.name, True).docstatus == 2, "Cancellation not persisted")
    wo.reload()
    wo.db_set("status", wo.get_status())
    return doc.name


