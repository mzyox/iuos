"""Row locks for ERPNext dispatch transactions on MariaDB."""

from contextlib import closing

import frappe


def install():
    from .assembly_store import install as install_bindings
    from .station_event import install as install_station_events
    from .reservation_store import install as install_reservations

    # One reusable InnoDB row per equipment or material, even before its first issue.
    frappe.db.sql_ddl("""
        CREATE TABLE IF NOT EXISTS `iuos_report_lock` (
            plant VARCHAR(140) NOT NULL,
            kind VARCHAR(12) NOT NULL,
            identifier VARCHAR(140) NOT NULL,
            PRIMARY KEY (plant, kind, identifier)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
    """)
    install_station_events()
    install_bindings()
    install_reservations()


def lock_scope(plant, kind, identifier):
    # The duplicate-key update takes an exclusive record lock until commit or rollback.
    frappe.db.sql(
        """INSERT INTO `iuos_report_lock` (plant, kind, identifier) VALUES (%s, %s, %s)
           ON DUPLICATE KEY UPDATE identifier=VALUES(identifier)""", (plant, kind, identifier))


def committed_rows(query, params):
    # The request's repeatable-read snapshot may predate a wait on the scope row.
    # A fresh primary connection sees the winner without locking other dispatches
    # whose target rows Frappe already holds during ordinary document saves.
    with closing(frappe.db.get_connection()) as connection, closing(connection.cursor()) as cursor:
        cursor.execute("START TRANSACTION READ ONLY")
        cursor.execute(query, params)
        fields = [column[0] for column in cursor.description]
        return [frappe._dict(zip(fields, row)) for row in cursor.fetchall()]


def other_actuals(doc, *, assembly=False):
    query = """SELECT name, order_id, unit_id, operation_id, resource_id, state, completed_quantity,
                      actual_starts_at, actual_ends_at
                 FROM `tabIUOS Dispatch Execution`
                WHERE plant_namespace=%s AND name!=%s AND state IN ('running','completed')"""
    params = (doc.plant_namespace, doc.name)
    if assembly:
        query += " AND operation_id=CONCAT('A/', unit_id)"
    else:
        query += " AND (resource_id=%s OR (order_id=%s AND unit_id=%s))"
        params += (doc.resource_id, doc.order_id, doc.unit_id)
    # Bulk saves can also have earlier, uncommitted reports on the request connection.
    # Actuals only advance from running to completed. Count each document once.
    rows = {r.name: r for r in committed_rows(query, params)}
    for row in frappe.db.sql(query, params, as_dict=True):
        if row.name not in rows or row.state == "completed":
            rows[row.name] = row
    return rows.values()
