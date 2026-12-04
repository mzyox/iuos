"""Authenticated station reports and their durable receipts share the Frappe POST transaction."""

from hashlib import sha256
import json

import frappe

from . import api, job_card
from .dispatch import DOCTYPE, OPERATORS, authorize, conflict, quantity as parse_quantity, timestamp


def install():
    frappe.db.sql_ddl("""
        CREATE TABLE IF NOT EXISTS `iuos_station_event` (
            event_id VARCHAR(140) NOT NULL PRIMARY KEY,
            payload_hash CHAR(64) NOT NULL,
            receipt TEXT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
    """)


def _claim(event):
    """Wait on the unique key. A rejected report rolls back its claim with its actuals."""
    fingerprint = sha256(json.dumps(event, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    identifier = event["event_id"]
    frappe.db.sql("""INSERT INTO `iuos_station_event` (event_id, payload_hash) VALUES (%s, %s)
                     ON DUPLICATE KEY UPDATE event_id=VALUES(event_id)""", (identifier, fingerprint))
    (stored, receipt), = frappe.db.sql(
        "SELECT payload_hash, receipt FROM `iuos_station_event` WHERE event_id=%s FOR UPDATE", (identifier,))
    if stored != fingerprint:
        conflict("This station event ID has already been used with different data.")
    return json.loads(receipt) if receipt is not None else None


def _identifier(value):
    if not isinstance(value, str) or not value or len(value) > 140 or value.strip() != value:
        conflict("Supply a non-empty identifier of at most 140 characters.")
    return value


def _target(kind, name):
    if kind not in ("Job Card", DOCTYPE):
        conflict("Select a Job Card or IUOS Dispatch Execution.")
    try:
        doc = frappe.get_doc(kind, name)
    except frappe.DoesNotExistError:
        conflict("The station event target does not exist.")
    if kind == "Job Card":
        job_card.authorize_job_card(doc, "write", OPERATORS)
    else:
        authorize(doc, "write", OPERATORS)
    return doc


def _report(event, doc):
    native = event["record_type"] == "Job Card"
    identity = ((doc.workstation, doc.work_order, doc.operation) if native
                else (doc.resource_id, doc.order_id, doc.operation_id))
    if identity != (event["workstation"], event["order_id"], event["operation_id"]):
        conflict("The station, order and operation must match the approved assignment.")
    starting = event["action"] == "start"
    if starting:
        if native:
            assigned = doc.for_quantity
        else:
            from .readiness import quantity_limit
            assigned = quantity_limit(doc)
        if event["quantity"] != assigned:
            conflict("The start quantity must match the assigned quantity.")
    transition = job_card.transition if native else api.transition
    return transition(name=doc.name, modified=str(doc.modified), action=event["action"],
                      occurred_at=event["occurred_at"], completed_quantity=None if starting else event["quantity"])


@frappe.whitelist(methods=["POST"])
def record(event_id=None, record_type=None, name=None, workstation=None, order_id=None, operation_id=None,
           action=None, occurred_at=None, quantity=None):
    """operation_id is the execution's operation name. quantity counts units being started or completed."""
    event = dict(event_id=_identifier(event_id), record_type=_identifier(record_type), name=_identifier(name),
                 workstation=_identifier(workstation), order_id=_identifier(order_id), operation_id=_identifier(operation_id),
                 action=action, occurred_at=timestamp(occurred_at).isoformat(), quantity=parse_quantity(quantity))
    if action not in ("start", "complete") or not event["quantity"]:
        conflict("A station report requires start or complete and a positive quantity.")
    doc = _target(record_type, name)
    previous = _claim(event)
    if previous is not None:
        return previous
    saved = _report(event, doc)
    receipt = {**event, "state": "running" if action == "start" else "completed",
               "reported_by": frappe.session.user, "modified": str(saved["modified"])}
    frappe.db.sql("UPDATE `iuos_station_event` SET receipt=%s WHERE event_id=%s",
                  (json.dumps(receipt, ensure_ascii=False), event_id))
    return receipt
