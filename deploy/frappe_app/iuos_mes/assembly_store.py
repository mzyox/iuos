"""Site-local Frappe persistence. All DML participates in the caller's transaction."""

from contextlib import contextmanager
from datetime import datetime
import json
from uuid import uuid4

import frappe

from .assembly_rules import digest, encode, require, token
from .report_locks import committed_rows, lock_scope


DOCTYPE = "IUOS Assembly Register"
MANAGERS = {"Manufacturing Manager"}
READERS = MANAGERS | {"Manufacturing User"}


def forbid(doc, method=None, *args, **kwargs):
    raise frappe.PermissionError("Assembly ownership is managed by the controlled binding service")


def install():
    if not frappe.db.exists("DocType", DOCTYPE):
        fields = [dict(fieldname=key, fieldtype=kind, label=label, reqd=1, read_only=1)
                  for key, kind, label in (("plant_namespace", "Data", "Plant"), ("object_key", "Small Text", "Object"),
                                           ("binding_data", "Long Text", "Controlled State"))]
        fields.extend(dict(fieldname=key, fieldtype="Data", label=label, read_only=1, search_index=1)
                      for key, label in (("parent_unit", "Parent"), ("parent_visit", "Visit")))
        perms = [dict(role=role, read=1, write=int(role in MANAGERS)) for role in sorted(READERS)]
        frappe.get_doc(dict(doctype="DocType", name=DOCTYPE, module="IUOS MES", custom=1, allow_rename=0,
                            fields=fields, permissions=perms)).insert(ignore_permissions=True)
    frappe.db.sql_ddl("""
        CREATE TABLE IF NOT EXISTS iuos_binding_event (
            plant VARCHAR(140) NOT NULL, event_id VARCHAR(140) NOT NULL,
            payload_hash CHAR(64) NOT NULL, receipt LONGTEXT NOT NULL,
            PRIMARY KEY(plant,event_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
    """)
    frappe.db.sql_ddl("""
        CREATE TABLE IF NOT EXISTS iuos_binding_catalog (
            plant VARCHAR(140) NOT NULL PRIMARY KEY, enrolled_by VARCHAR(140) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
    """)


def enabled(plant):
    plants = frappe.conf.get("iuos_assembly_plants")
    return isinstance(plants, (list, tuple)) and plant in plants


def authorize(plant, roles):
    if not enabled(token(plant)) or not roles.intersection(frappe.get_roles()) or frappe.session.user == "Guest":
        raise frappe.PermissionError("Assembly service not authorized for this role and plant")


def permitted(doc, permission):
    if not frappe.has_permission(doc.doctype, ptype=permission, doc=doc):
        raise frappe.PermissionError("Missing object permission for assembly operation")


@contextmanager
def atomic():
    name = "assembly_" + uuid4().hex
    frappe.db.savepoint(name)
    try:
        yield
    except Exception:
        frappe.db.rollback(save_point=name)
        raise


def create(plant, rows):
    if any(row.get("segment_id") for row in rows.values()):
        require(frappe.get_meta("IUOS Dispatch Execution").has_field("segment_id"),
                "A segmented visit requires native dispatch segment identity")
    existing = frappe.db.sql("SELECT plant FROM iuos_binding_catalog WHERE plant=%s", (plant,))
    require(not existing, "Plant assembly registry already exists")
    # Only enrollment creates this unique row. No operational transaction locks a catalog.
    frappe.db.sql("INSERT INTO iuos_binding_catalog (plant,enrolled_by) VALUES (%s,%s)", (plant, frappe.session.user))
    for key, row in sorted(rows.items()):
        now, actor = datetime.now(), frappe.session.user
        frappe.db.sql("""INSERT INTO `tabIUOS Assembly Register`
            (name, creation, modified, owner, modified_by, docstatus, idx, plant_namespace, object_key, binding_data,
             parent_unit, parent_visit) VALUES (%s,%s,%s,%s,%s,0,0,%s,%s,%s,%s,%s)""",
            (digest([plant, key]), now, now, actor, actor, plant, key, encode(row),
             row["unit_id"] if key.startswith("assembly:") else None, row.get("operation_instance_id")))


def _decode(plant, result, permission):
    rows = {}
    for data in result:
        key = data["object_key"]
        require(data["plant_namespace"] == plant and data["name"] == digest([plant, key]) and key not in rows,
                "Invalid register address")
        if permission:
            permitted(frappe.get_doc(dict(doctype=DOCTYPE, **data)), permission)
        rows[key] = json.loads(data["binding_data"])
        if key.startswith("assembly:"):
            require(data["parent_unit"] == rows[key]["unit_id"]
                    and data["parent_visit"] == rows[key]["operation_instance_id"], "Conflicting parent index")
    return rows


def read(plant, permission="read"):
    result = frappe.db.sql("SELECT * FROM `tabIUOS Assembly Register` WHERE plant_namespace=%s", (plant,), as_dict=True)
    return _decode(plant, result, permission)


def visit_slots(plant, doc):
    query = """SELECT * FROM `tabIUOS Assembly Register`
               WHERE plant_namespace=%s AND (parent_unit=%s OR parent_visit=%s)"""
    return _decode(plant, committed_rows(query, (plant, doc.unit_id, doc.get("operation_instance_id"))), None)


def locked(plant, keys, permission="write"):
    result = []
    for key in sorted(set(keys)):
        rows = frappe.db.sql("SELECT * FROM `tabIUOS Assembly Register` WHERE name=%s FOR UPDATE",
                             (digest([plant, key]),), as_dict=True)
        require(len(rows) == 1 and rows[0]["object_key"] == key, "Unregistered assembly object")
        result.extend(rows)
    return _decode(plant, result, permission)


def update(plant, key, row):
    frappe.db.sql("""UPDATE `tabIUOS Assembly Register` SET binding_data=%s, modified_by=%s, modified=%s
                     WHERE name=%s""", (encode(row), frappe.session.user, datetime.now(), digest([plant, key])))


def order_revision(plant, row, lock):
    doc = frappe.get_doc("Sales Order", row["sales_order"], for_update=lock)
    permitted(doc, "read")
    items = [item for item in doc.get("items") if item.get("custom_iuos_vehicle_id") == row["unit_id"]]
    require(doc.docstatus == 1 and doc.get("status") not in ("Closed", "Completed", "Cancelled", "On Hold")
            and doc.custom_iuos_plant_namespace == plant and doc.custom_iuos_order_id == row["order_id"]
            and len(items) == 1 and items[0].qty == 1, "Parent is not a submitted one-piece Sales Order line")
    return digest([plant, doc.name, row["order_id"], str(doc.modified)])


def matching(row, doc):
    return all(row[k] == doc.get(k) for k in ("order_id", "operation_instance_id", "visit_index",
               "operation_id", "unit_id", "route_version", "sales_order")) and row["segment_id"] == (doc.get("segment_id") or "")


def actual(plant, slot, lock):
    query = """SELECT * FROM `tabIUOS Dispatch Execution` WHERE plant_namespace=%s AND (unit_id=%s OR operation_instance_id=%s)
               AND state IN ('running','completed')"""
    values = plant, slot["unit_id"], slot["operation_instance_id"]
    facts = committed_rows(query, values) if lock else frappe.db.sql(query, values, as_dict=True)
    matches = []
    for fact in facts:
        if fact.get("operation_instance_id") == slot["operation_instance_id"]:
            require(matching(slot, fact) and fact.get("actual_starts_at"), "Conflicting reported assembly visit")
            matches.append(fact)
        elif fact["operation_id"] in (
                slot["operation_id"], slot["operation_id"] + "/" + slot["unit_id"]):
            raise ValueError("Ambiguous historical assembly operation")
    require(len(matches) <= 1, "Duplicate physical assembly visit")
    return bool(matches)


def event(plant, key, *, lock=False):
    if lock:
        lock_scope(plant, "bind-event", key)
    query = "SELECT payload_hash, receipt FROM iuos_binding_event WHERE plant=%s AND event_id=%s"
    values = plant, token(key)
    rows = frappe.db.sql(query, values, as_dict=True)
    if lock and not rows:
        # Append-only receipts. After the key lock a fresh read sees a concurrent
        # winner without taking a next-key lock on an unrelated missing event.
        rows = committed_rows(query, values)
    return (rows[0]["payload_hash"], json.loads(rows[0]["receipt"])) if rows else (None, None)


def record(plant, key, fingerprint, receipt):
    frappe.db.sql("INSERT INTO iuos_binding_event (plant,event_id,payload_hash,receipt) VALUES (%s,%s,%s,%s)",
                  (plant, key, fingerprint, encode(receipt)))
