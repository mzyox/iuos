"""Enforce reporting on managed native Job Cards, including ordinary REST and Desk saves."""

from zoneinfo import ZoneInfo

import frappe
from frappe.utils import get_datetime, get_system_timezone, now_datetime

from .dispatch import OPERATORS, PLANNERS, conflict, quantity, timestamp
from .job_material import check_materials, lock_materials
from .report_locks import committed_rows, lock_scope


def _order(doc):
    if not doc.work_order or not frappe.get_meta("Work Order").has_field("custom_iuos_plant_namespace"):
        return None
    order = frappe.get_doc("Work Order", doc.work_order)
    return order if order.get("custom_iuos_plant_namespace") else None


def authorize_job_card(doc, permission, roles):
    if not roles.intersection(frappe.get_roles()) or not frappe.has_permission("Job Card", ptype=permission, doc=doc):
        frappe.throw("Insufficient Job Card permission.", exc=frappe.PermissionError)


def _time(value):
    if not value:
        conflict("A reporting timestamp is required.")
    stamp = get_datetime(value)
    if stamp.tzinfo is not None or stamp.microsecond or stamp > now_datetime():
        conflict("Report a whole second in site time, no later than now.")
    return stamp


def _schedule(doc):
    return (doc.workstation, doc.get("custom_iuos_process_version") or "",
            tuple((get_datetime(t.from_time), get_datetime(t.to_time)) for t in doc.scheduled_time_logs))


def _check_route(doc, order, start):
    if order.docstatus != 1 or order.status in ("Closed", "Cancelled", "Stopped", "Completed"):
        conflict("The Work Order is not active.")
    step = next((r for r in order.operations if r.name == doc.operation_id and r.operation == doc.operation), None)
    if not step:
        conflict("The Job Card does not match its work order operation.")
    prior = [r for r in order.operations if ((r.sequence_id or 0) < (step.sequence_id or 0)
                                           or not step.sequence_id and r.idx < step.idx)]
    for previous in prior:
        rows = committed_rows(
            """SELECT c.name, c.docstatus, c.total_completed_qty, c.for_quantity, MAX(t.to_time) AS ended
                 FROM `tabJob Card` c LEFT JOIN `tabJob Card Time Log` t
                   ON t.parent=c.name AND t.parentfield='time_logs'
                WHERE c.work_order=%s AND c.operation_id=%s AND c.docstatus<2
                GROUP BY c.name, c.docstatus, c.total_completed_qty, c.for_quantity""", (order.name, previous.name))
        if not rows or any(r.docstatus != 1 or r.total_completed_qty < r.for_quantity
                           or not r.ended or r.ended > start for r in rows):
            conflict("Complete predecessor Job Cards before starting this operation.")


def _capacity(doc, start):
    if not doc.workstation:
        conflict("A workstation assignment is required.")
    lock_scope("Workstation", "station", doc.workstation)
    query = """SELECT DISTINCT c.name FROM `tabJob Card` c
             JOIN `tabJob Card Time Log` t ON t.parent=c.name AND t.parentfield='time_logs'
            WHERE c.name!=%s AND c.docstatus<2 AND c.workstation=%s
              AND t.from_time IS NOT NULL AND (t.to_time IS NULL OR t.to_time>%s)"""
    params = (doc.name, doc.workstation, start)
    occupied = {r.name for r in committed_rows(query, params)}
    occupied.update(r.name for r in frappe.db.sql(query, params, as_dict=True))
    if len(occupied) >= doc.get_production_capacity():
        conflict("The workstation is occupied by another Job Card.")


def validate(doc, method=None):
    before = doc.get_doc_before_save()
    if before and before.work_order != doc.work_order and _order(before):
        conflict("Cannot move a managed Job Card to another work order.")
    order = _order(doc)
    if not order:
        return
    if before and (before.operation_id, before.operation, before.for_quantity) != (
            doc.operation_id, doc.operation, doc.for_quantity):
        conflict("Managed operation identity and quantity cannot change.")
    if not doc.time_logs:
        if (doc.docstatus or doc.total_completed_qty or doc.actual_start_date or doc.actual_end_date or
                (before and before.time_logs)):
            conflict("A Job Card cannot remove or fabricate actuals.")
        if before and _schedule(doc) != _schedule(before):
            authorize_job_card(doc, "write", PLANNERS)
        return
    authorize_job_card(doc, "submit" if doc.docstatus else "write", OPERATORS)
    if not before or len(doc.time_logs) != 1 or _schedule(doc) != _schedule(before):
        conflict("Reporting must preserve the approved assignment and a single work interval.")
    log = doc.time_logs[0]
    start = _time(log.from_time)
    if not before.time_logs:
        if log.to_time or log.completed_qty or doc.docstatus or not doc.get("custom_iuos_process_version"):
            conflict("Start a dispatched Job Card before completing it.")
        _capacity(doc, start)
        _check_route(doc, order, start)
        check_materials(doc, order)
    else:
        old = before.time_logs[0]
        if before.docstatus or old.to_time or get_datetime(old.from_time) != start or old.employee != log.employee:
            conflict("Job Card actuals cannot be changed retrospectively.")
        if doc.docstatus != 1 or not log.to_time or _time(log.to_time) <= start:
            conflict("A running Job Card must be submitted with an increasing end time.")
        if log.completed_qty != doc.for_quantity or log.completed_qty <= 0:
            conflict("Report the assigned quantity exactly once.")
        doc.actual_start_date, doc.actual_end_date = log.from_time, log.to_time


def immutable(doc, method=None):
    if _order(doc):
        conflict("Submitted Job Card actuals are immutable.")


def cancel(doc, method=None):
    if _order(doc):
        authorize_job_card(doc, "cancel", {"System Manager"})


def on_trash(doc, method=None):
    if doc.time_logs and _order(doc):
        authorize_job_card(doc, "delete", {"System Manager"})


class ManagedJobCard:
    def check_if_latest(self):
        # Lock the shared scope before Frappe locks each card's (possibly
        # empty) time-log range. Reversing that order deadlocks the first
        # insert against the competing request's child-table gap lock.
        if self.time_logs and self.workstation and not self.is_new() and (order := _order(self)):
            lock_scope("Workstation", "station", self.workstation)
            lock_materials(self, order)
        return super().check_if_latest()

    # ERPNext's default Desk timers persist child rows before calling save().
    # Preserve the pre-report image for validation by saving the parent once.
    @frappe.whitelist(methods=["POST"])
    def start_timer(self, **kwargs):
        if not _order(self):
            return super().start_timer(**kwargs)
        employees = kwargs.get("employees") or []
        if isinstance(employees, str):
            employees = [{"employee": employees}]
        if len(employees) > 1:
            conflict("Report a single work interval and employee.")
        employee = employees[0].get("employee") if employees else None
        _post(self, "start", _time(kwargs.get("start_time")), None, employee)

    @frappe.whitelist(methods=["POST"])
    def complete_job_card(self, **kwargs):
        if not _order(self):
            return super().complete_job_card(**kwargs)
        if kwargs.get("pending_qty") or kwargs.get("process_loss_qty"):
            conflict("Submit a single full-quantity completion.")
        _post(self, "complete", _time(kwargs.get("end_time")), kwargs.get("qty"), None)

    def validate_sequence_id(self):
        # ERPNext normally runs its progress check on a draft plan-only update
        # too. Defer that check only until the first recorded work interval.
        if self.docstatus == 0 and not self.time_logs and not self.total_completed_qty and _order(self):
            return
        super().validate_sequence_id()


@frappe.whitelist(methods=["POST"])
def transition(name, modified, action, occurred_at, completed_quantity=None, employee=None):
    doc = frappe.get_doc("Job Card", name)
    authorize_job_card(doc, "write", OPERATORS)
    if not _order(doc) or not modified or get_datetime(modified) != get_datetime(doc.modified):
        conflict("Refresh this managed Job Card before reporting.")
    instant = timestamp(occurred_at).astimezone(ZoneInfo(get_system_timezone())).replace(tzinfo=None)
    try:
        _post(doc, action, instant, completed_quantity, employee)
    except frappe.TimestampMismatchError:
        conflict("Refresh this managed Job Card before reporting.")
    return doc.as_dict()


def _post(doc, action, instant, completed_quantity, employee):
    if doc.docstatus or doc.is_paused:
        conflict("This Job Card is not open for reporting.")
    if action == "start" and not doc.time_logs and completed_quantity is None:
        doc.append("time_logs", {"from_time": instant, "employee": employee})
        doc.save()
    elif action == "complete" and len(doc.time_logs) == 1 and not doc.time_logs[0].to_time:
        doc.time_logs[0].to_time = instant
        doc.time_logs[0].completed_qty = quantity(completed_quantity)
        doc.pending_qty = 0
        doc.submit()
    else:
        conflict("Invalid or repeated Job Card transition.")
