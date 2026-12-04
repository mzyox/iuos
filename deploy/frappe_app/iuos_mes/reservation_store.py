"""Transactional site-only catalog and receipt evidence. Stock itself remains native ERPNext."""

import json

import frappe

from .assembly_rules import digest, encode, require, token
from .report_locks import lock_scope
from .reservation_rules import lot


def install():
    frappe.db.sql_ddl("""
        CREATE TABLE IF NOT EXISTS iuos_sre_mapping (
            scope CHAR(64) NOT NULL PRIMARY KEY, plant VARCHAR(140) NOT NULL,
            material_row VARCHAR(140) NOT NULL UNIQUE, mapping LONGTEXT NOT NULL,
            epoch BIGINT NOT NULL DEFAULT 0, active_key VARCHAR(140),
            INDEX (plant)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
    """)
    frappe.db.sql_ddl("""
        CREATE TABLE IF NOT EXISTS iuos_sre_event (
            plant VARCHAR(140) NOT NULL, event_id VARCHAR(140) NOT NULL,
            payload_hash CHAR(64) NOT NULL, receipt LONGTEXT NOT NULL,
            PRIMARY KEY(plant,event_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
    """)


def authorize(plant, role="Stock Manager"):
    plants = frappe.conf.get("iuos_reservation_plants")
    if (not isinstance(plants, (list, tuple)) or token(plant) not in plants
            or role not in frappe.get_roles() or frappe.session.user == "Guest"):
        raise frappe.PermissionError("Stock reservation service unavailable to this plant or role")


def enroll(plant, row):
    require(set(row) == {"work_order", "sales_order", "value"}, "Invalid Work Order mapping")
    for k in ("work_order", "sales_order"):
        token(row[k])
    value = row["value"]
    # Physical lot and Work Order line are each globally unique, including across plants.
    frappe.db.sql("""INSERT INTO iuos_sre_mapping (scope,plant,material_row,mapping)
                     VALUES (%s,%s,%s,%s)""",
                  (digest(lot(value)), plant, value["material_row_id"], encode(row)))


def rows(plant, value=None):
    query = "SELECT scope,mapping,epoch,active_key FROM iuos_sre_mapping WHERE plant=%s"
    args = (plant,)
    if value is not None:
        query += " AND scope=%s FOR UPDATE"
        args += (digest(lot(value)),)
    result = []
    for scope, mapping, epoch, active in frappe.db.sql(query, args):
        row = json.loads(mapping)
        require(scope == digest(lot(row["value"])) and (value is None or value == row["value"]),
                "Unknown or incorrect Work Order mapping")
        result.append(dict(row, epoch=epoch, active_key=active))
    require(result, "Unregistered lot")
    return result


def event(plant, key, lock=False):
    query = "SELECT payload_hash,receipt FROM iuos_sre_event WHERE plant=%s AND event_id=%s"
    if lock:
        lock_scope(plant, "sre-event", token(key))
        query += " FOR UPDATE"
    result = frappe.db.sql(query, (plant, token(key)))
    return (result[0][0], json.loads(result[0][1])) if result else (None, None)


def advance(plant, row, active):
    scope = digest(lot(row["value"]))
    frappe.db.sql("UPDATE iuos_sre_mapping SET epoch=epoch+1,active_key=%s WHERE plant=%s AND scope=%s",
                  (active, plant, scope))


def record(plant, fingerprint, receipt):
    frappe.db.sql("INSERT INTO iuos_sre_event (plant,event_id,payload_hash,receipt) VALUES (%s,%s,%s,%s)",
                  (plant, receipt["idempotency_key"], fingerprint, encode(receipt)))
