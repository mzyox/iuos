"""Atomic Frappe business actions. The enclosing POST commits on success."""

from contextvars import ContextVar
from datetime import UTC, datetime

import frappe
from frappe.utils import get_datetime

from .dispatch import DOCTYPE, OPERATORS, PLANNERS, authorize, conflict, pristine, quantity, timestamp


validation_reset_plant = ContextVar("iuos_validation_reset_plant", default=None)


def current_doc(name, modified, permission, roles):
    if not isinstance(name, str) or not name or not isinstance(modified, str) or not modified:
        conflict("The dispatch name and last observed modification time are required.")
    try:
        doc = frappe.get_doc(DOCTYPE, name, for_update=True)
    except frappe.DoesNotExistError:
        conflict("This dispatch no longer exists.")
    authorize(doc, permission, roles)
    try:
        matches = get_datetime(modified) == get_datetime(doc.modified)
    except (TypeError, ValueError, OverflowError):
        matches = False
    if not matches:
        conflict("The dispatch has changed. Refresh the document before continuing.")
    return doc


@frappe.whitelist(methods=["POST"])
def transition(name, modified, action, occurred_at=None, completed_quantity=None):
    doc = current_doc(name, modified, "write", OPERATORS)
    stamp = (datetime.now(UTC).replace(microsecond=0) if occurred_at is None else timestamp(occurred_at)).isoformat()
    if action == "start" and doc.state == "scheduled" and completed_quantity is None:
        doc.state = "running"
        doc.actual_starts_at = stamp
    elif action == "complete" and doc.state == "running":
        doc.state = "completed"
        doc.completed_quantity = 1 if completed_quantity is None else quantity(completed_quantity)
        doc.actual_ends_at = stamp
    else:
        conflict("Invalid or repeated shop-floor action.")
    doc.save()
    return doc.as_dict()


@frappe.whitelist(methods=["POST"])
def delete_scheduled(name, modified, plant_namespace):
    doc = current_doc(name, modified, "delete", PLANNERS)
    if plant_namespace != doc.plant_namespace or not pristine(doc):
        conflict("Deleting this dispatch would remove reported actuals or cross plant boundaries.")
    frappe.delete_doc(DOCTYPE, doc.name)
    return {"name": doc.name}


@frappe.whitelist(methods=["POST"])
def reset_validation_dispatch(plant_namespace):
    frappe.only_for("System Manager")
    if not isinstance(plant_namespace, str) or not plant_namespace or (
            frappe.conf.get("iuos_validation_reset_plant") != plant_namespace):
        frappe.throw("This site does not allow reset of this validation plant.", exc=frappe.PermissionError)
    rows = frappe.db.sql("SELECT name FROM `tabIUOS Dispatch Execution` WHERE plant_namespace=%s FOR UPDATE",
                         (plant_namespace,))
    token = validation_reset_plant.set(plant_namespace)
    try:
        for (name,) in rows:
            frappe.delete_doc(DOCTYPE, name)
    finally:
        validation_reset_plant.reset(token)
    return {"deleted": len(rows)}
