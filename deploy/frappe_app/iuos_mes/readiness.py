"""Check the shop-floor report against native shift orders, routing and receipts."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import get_time, getdate

from .dispatch import RULES, conflict, timestamp
from .report_locks import committed_rows, lock_scope, other_actuals


ROUTES = {"raw": ("W", "P", "A"), "white": ("P", "A"), "painted": ("A",)}


def quantity_limit(doc):
    if doc.unit_id:
        return 1
    if doc.sales_order:
        rows = frappe.db.sql("SELECT total_qty FROM `tabSales Order` WHERE name=%s LOCK IN SHARE MODE",
                             (doc.sales_order,))
        return rows[0][0] if rows else 0
    return 1


def vehicle_orders(plant, sales_order=None):
    rows = frappe.db.sql(
        """SELECT so.name AS sales_order, so.custom_iuos_order_id AS order_id,
                  soi.custom_iuos_vehicle_id AS unit_id, soi.custom_iuos_opening_state AS opening_state,
                  soi.custom_iuos_vehicle_options AS vehicle_options, soi.qty
             FROM `tabSales Order` so JOIN `tabSales Order Item` soi ON soi.parent=so.name
            WHERE so.custom_iuos_plant_namespace=%s AND so.docstatus!=2
              AND (%s IS NULL OR so.name=%s) LOCK IN SHARE MODE""", (plant, sales_order, sales_order), as_dict=True)
    result = {}
    for row in rows:
        key = row.order_id, row.unit_id
        if key in result or row.qty != 1 or row.opening_state not in ROUTES:
            conflict("Invalid vehicle identity or opening state on the native sales order.")
        result[key] = row
    return result


def _reentry_ready(doc, start):
    """A named unit outside an automotive ruleset needs its versioned, approved visit chain."""
    if not doc.get("operation_instance_id") or not doc.get("route_version"):
        conflict("No versioned routing is available for this unit.")
    lock_scope(doc.plant_namespace, "unit", doc.unit_id)
    visits = committed_rows(
        """SELECT name, operation_id, operation_instance_id, visit_index, route_version, starts_at, ends_at,
                  state, completed_quantity, actual_ends_at FROM `tabIUOS Dispatch Execution`
            WHERE plant_namespace=%s AND order_id=%s AND unit_id=%s""",
        (doc.plant_namespace, doc.order_id, doc.unit_id))
    if (not any((r.visit_index or 1) > 1 for r in visits)
            or not all(r.operation_instance_id and r.route_version for r in visits)
            or len({r.operation_instance_id for r in visits}) != len(visits)
            or len({(r.operation_id, r.visit_index) for r in visits}) != len(visits)):
        conflict("Expected an unambiguous approved re-entry route.")
    route = sorted(visits, key=lambda r: timestamp(r.starts_at, actual=False))
    if any(timestamp(a.ends_at, actual=False) > timestamp(b.starts_at, actual=False) for a, b in zip(route, route[1:])):
        conflict("Approved visits overlap on the same physical unit.")
    for row in route:
        if row.name == doc.name:
            return
        if row.state != "completed" or row.completed_quantity != 1 or timestamp(row.actual_ends_at) > start:
            conflict(f"Predecessor visit {row.operation_instance_id} has not completed at the reported start.")
    conflict("The reported visit does not belong to the approved re-entry route.")


def check_ready(doc, others, start):
    versions = frappe.db.sql(
        "SELECT modified FROM `tabIUOS Automotive Planning Rules` WHERE name=%s LOCK IN SHARE MODE",
        (doc.plant_namespace,)) if frappe.db.table_exists(RULES) else []
    if not versions:
        if doc.unit_id:
            _reentry_ready(doc, start)
        return
    rules = frappe.get_doc(RULES, doc.plant_namespace)
    if rules.modified != versions[0][0]:
        conflict("Routing or material requirements changed. Refresh and retry.")
    units = vehicle_orders(doc.plant_namespace, doc.sales_order)
    vehicle = units.get((doc.order_id, doc.unit_id))
    if not vehicle or vehicle.sales_order != doc.sales_order:
        conflict("No matching vehicle on the native sales order.")
    route = ROUTES[vehicle.opening_state]
    stage = doc.operation_id.partition("/")[0]
    if stage not in route or doc.operation_id != f"{stage}/{doc.unit_id}":
        conflict("Operation is outside the vehicle's routing.")
    zone = ZoneInfo(rules.custom_iuos_shift_timezone)
    shift_day = getdate(rules.custom_iuos_shift_date)
    anchor = datetime.combine(shift_day, get_time(rules.custom_iuos_shift_start), zone)
    if start < anchor:
        conflict("The report precedes the opening of this shift.")
    if ix := route.index(stage):
        predecessor = route[ix - 1]
        rows = [r for r in others if r.order_id == doc.order_id and r.unit_id == doc.unit_id
                and r.operation_id == f"{predecessor}/{doc.unit_id}"]
        travel = rules.get((predecessor + stage).lower() + "_transport_s")
        if len(rows) != 1 or rows[0].state != "completed" or rows[0].completed_quantity != 1:
            conflict(f"Predecessor {predecessor}/{doc.unit_id} has not been completed.")
        if travel is None or travel < 0 or start < timestamp(rows[0].actual_ends_at) + timedelta(seconds=travel):
            conflict("Required transfer time has not elapsed.")
    if stage == "A" and rules.get("material_requirements"):
        check_materials(doc, rules, vehicle, start, anchor)


def options_for(unit):
    return {line.strip() for line in (unit.vehicle_options or "").splitlines()}


def check_materials(doc, rules, vehicle, start, anchor):
    requirements = defaultdict(dict)
    for row in rules.material_requirements:
        items = requirements[row.option_code]
        if (row.stage_code != "A" or row.consume_point != "start" or row.item_code in items
                or row.quantity <= 0):
            conflict("Invalid material requirements on the native planning rules.")
        items[row.item_code] = row.quantity

    needed = {item for option in options_for(vehicle) for item in requirements.get(option, {})}
    if not needed:
        return
    # All reporters take the equipment first, then their material keys in the same order.
    for item in sorted(needed):
        lock_scope(doc.plant_namespace, "material", item)
    units = vehicle_orders(doc.plant_namespace)
    others = other_actuals(doc, assembly=True)
    ledger = defaultdict(list)
    for receipt in frappe.db.sql(
        """SELECT item_code, available_time, quantity FROM `tabIUOS Automotive Material Supply`
            WHERE plant_namespace=%s AND item_code IN %s LOCK IN SHARE MODE""",
        (doc.plant_namespace, tuple(sorted(needed))), as_dict=True):
        if receipt.quantity <= 0:
            conflict("Expected a positive native material receipt quantity.")
        instant = datetime.combine(anchor.date(), get_time(receipt.available_time), anchor.tzinfo)
        ledger[receipt.item_code].append((max(instant, anchor).astimezone(UTC), 0, receipt.quantity))
    issues = [(doc, start)]
    issues.extend((r, timestamp(r.actual_starts_at)) for r in others if r.operation_id == f"A/{r.unit_id}")
    for row, instant in issues:
        unit = units.get((row.order_id, row.unit_id))
        if not unit:
            conflict("Material already issued to a vehicle cannot be reconciled to its sales order.")
        for option in options_for(unit):
            for item, count in requirements.get(option, {}).items():
                if item in needed:
                    ledger[item].append((instant, 1, -count))
    for item, changes in ledger.items():
        balance = 0
        for _, _, delta in sorted(changes):
            balance += delta
            if balance < 0:
                conflict(f"Insufficient material {item} at the actual time of issue.")
