"""Document lifecycle rules, shared by Frappe Desk, REST and shop-floor actions."""

from datetime import UTC, datetime

import frappe

from .report_locks import lock_scope, other_actuals

DOCTYPE = "IUOS Dispatch Execution"
RULES = "IUOS Automotive Planning Rules"
PLANNERS = {"System Manager", "Manufacturing Manager"}
OPERATORS = PLANNERS | {"Manufacturing User"}
IDENTITY = ("operation_instance_id", "visit_index", "route_version", "dispatch_key", "execution_id", "plant_namespace", "sales_order", "order_id", "unit_id", "operation_id")
ASSIGNMENT = ("resource_id", "starts_at", "ends_at", "process_version")


class DispatchConflict(frappe.ValidationError):
    http_status_code = 409


def conflict(message):
    frappe.throw(message, exc=DispatchConflict)


def authorize(doc, permission, roles):
    if (not roles.intersection(frappe.get_roles())
            or not frappe.has_permission(DOCTYPE, ptype=permission, doc=doc)):
        frappe.throw("Insufficient permission for this dispatch operation.", exc=frappe.PermissionError)


def timestamp(value, *, actual=True):
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.utcoffset() is not None and (not actual or not stamp.microsecond):
            stamp = stamp.astimezone(UTC)
            if not actual or stamp <= datetime.now(UTC):
                return stamp
    except (TypeError, ValueError, OverflowError):
        pass
    conflict("Provide a timezone-aware ISO timestamp. Actual times must be whole seconds in the past or present.")


def quantity(value):
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or value < 0:
        conflict("Completed quantity must be a non-negative integer.")
    return value


def pristine(doc):
    return (doc.state == "scheduled" and quantity(doc.completed_quantity) == 0
            and not doc.actual_starts_at and not doc.actual_ends_at)


def changed(doc, before, fields):
    def value(row, key):
        if key == "visit_index":
            return row.get(key) or 1
        if key == "operation_instance_id" and not row.get(key):
            op, unit = row.get("operation_id"), row.get("unit_id")
            base = f"{op}/{unit}" if unit and not op.endswith("/" + unit) else op
            visit = row.get("visit_index") or 1
            return base if visit == 1 else f"{base}#{visit}"
        return row.get(key) or ""
    return any(value(doc, key) != value(before, key) for key in fields)


def check_line(doc, others, start, end=None):
    for row in others:
        if row.resource_id != doc.resource_id:
            continue
        if row.state == "running":
            conflict(f"Equipment {doc.resource_id} is already running {row.operation_id}.")
        if timestamp(row.actual_ends_at) > start and (end is None or end > timestamp(row.actual_starts_at)):
            conflict(f"Reported time overlaps completed work on {doc.resource_id}.")


def validate(doc, method=None):
    visit = doc.get("visit_index")
    if visit is not None and (type(visit) is not int or visit < 1):
        conflict("Visit index must be a positive integer.")
    before = doc.get_doc_before_save()
    if before and changed(doc, before, IDENTITY):
        conflict("Dispatch identity is immutable.")
    if before is None or doc.state == before.state == "scheduled":
        authorize(doc, "create" if before is None else "write", PLANNERS)
        if not pristine(doc):
            conflict("A new or scheduled dispatch must have no actuals.")
        if timestamp(doc.ends_at, actual=False) <= timestamp(doc.starts_at, actual=False):
            conflict("Scheduled end must follow scheduled start.")
        return
    authorize(doc, "write", OPERATORS)
    if changed(doc, before, ASSIGNMENT):
        conflict("Reporting must preserve the approved assignment and process version.")
    from .readiness import check_ready, quantity_limit

    lock_scope(doc.plant_namespace, "equipment", doc.resource_id)

    if before.state == "scheduled" and doc.state == "running" and pristine(before):
        if quantity(doc.completed_quantity) or doc.actual_ends_at:
            conflict("Starting a dispatch cannot register a completion.")
        start = timestamp(doc.actual_starts_at)
        others = other_actuals(doc)
        check_line(doc, others, start)
        check_ready(doc, others, start)
        return
    if before.state == "running" and doc.state == "completed" and not before.actual_ends_at:
        if changed(doc, before, ("actual_starts_at",)) or quantity(before.completed_quantity):
            conflict("Completion must preserve the original start.")
        start, end = timestamp(doc.actual_starts_at), timestamp(doc.actual_ends_at)
        if end <= start or not 0 < quantity(doc.completed_quantity) <= quantity_limit(doc):
            conflict("Completion requires a later end and a quantity within the order.")
        check_line(doc, other_actuals(doc), start, end)
        return
    conflict(f"Cannot report transition {before.state} to {doc.state}.")


def on_trash(doc, method=None):
    from .api import validation_reset_plant

    # delete_doc holds a row lock, but its Document can come from a consistent
    # snapshot. Read the current row before authorizing removal.
    current = frappe.get_doc(DOCTYPE, doc.name, for_update=True)
    authorize(current, "delete", PLANNERS)
    if validation_reset_plant.get() != current.plant_namespace and not pristine(current):
        conflict("An execution with reported actuals cannot be deleted.")
