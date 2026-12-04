"""Disposable ERPNext Work Order routing and independently observed Job Card assignments."""

from dataclasses import asdict, replace
from datetime import UTC, datetime

from iuos.adapters.erpnext_mes import ERPNextMesAdapter
from iuos.adapters.shift_erp import erp_client
from iuos.domain import sha256_hex
from tests.fakes.prerequisite_site import WMS, MES
from tests.integration.prereq_station import Workstation


ROUTING = """
def job_operations():
    from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
    fields = ("unit_id", "operation_instance_id", "visit_index", "route_version", "process_version")
    specs = [dict(fieldname="custom_iuos_" + name, label="IUOS " + name.replace("_", " ").title(),
                  fieldtype="Int" if name == "visit_index" else "Data", no_copy=1)
             for name in fields if not frappe.get_meta("Job Card").has_field("custom_iuos_" + name)]
    if specs:
        create_custom_fields({"Job Card": specs})
        frappe.db.commit()
    rows = []
    for op, machine, role, seconds, sequence in (("battery", "D3-M1", "D3-R1", 3, 1),
            ("chassis", "D3-M1b", "D3-R1", 2, 1), ("marriage", "D3-M2", "D3-R2", 2, 2)):
        if not frappe.db.exists("Operation", op):
            create("Operation", name=op)
        if not frappe.db.exists("Workstation", machine):
            create("Workstation", workstation_name=machine, workstation_type=role, production_capacity=1)
        rows.append(dict(operation=op, description=op, workstation=machine, workstation_type=role,
                         time_in_mins=round(seconds/60, 6), fixed_time=1, sequence_id=sequence))
    return rows

def configure_cards(wo):
    if wo.name != "O" or wo.sales_order != so.name:
        raise ValueError("Wrong Work Order or Sales Order")
    cards = frappe.get_all("Job Card", filters={"work_order": wo.name}, fields=["name", "operation", "docstatus"])
    units = {"battery": "battery-01", "chassis": "chassis-01", "marriage": "P"}
    if len(cards) != 3 or set(r.operation for r in cards) != set(units) or any(r.docstatus for r in cards):
        raise ValueError("Native Job Cards missing or not in draft")
    for row in cards:
        doc = frappe.get_doc("Job Card", row.name)
        unit = units[row.operation]
        # ERP converts fractional minutes into microseconds. Seed exact native seconds before any capture.
        start = now_datetime().replace(microsecond=0) + timedelta(minutes=20 if row.operation == "marriage" else 10)
        seconds = 3 if row.operation == "battery" else 2
        end = start + timedelta(seconds=seconds)
        minutes = round(seconds / 60, 6)
        doc.set("scheduled_time_logs", [dict(from_time=start, to_time=end, time_in_mins=minutes)])
        doc.update(dict(custom_iuos_unit_id=unit, custom_iuos_operation_instance_id=row.operation + "/" + unit,
                        custom_iuos_visit_index=1, custom_iuos_route_version="r", custom_iuos_process_version="initial-r",
                        expected_start_date=start, expected_end_date=end, time_required=minutes))
        doc.save()
"""


def native_jobs(test, backend, credentials, aps):
    from tests.integration.test_native_prereq_station import assembly_port, isolated_fixture, stock_port

    assembly = assembly_port(backend)
    stock, inventory = stock_port(backend, job_cards=True)
    ports = {WMS: stock, MES: assembly}
    original = isolated_fixture(ports, inventory_source=inventory)
    test.erp = erp_client({"site_host": "frontend"}, credentials)
    test.mes = ERPNextMesAdapter(**credentials, plant_namespace="plant", site_host="frontend", work_order_ids=("O",))
    test.initial_cards = _cards(test)
    test.initial_execution = test.mes.read_executions(("O",))
    test.assertEqual(len(test.initial_execution), 3)
    test.assertTrue(all(not r.assignment_locked() and r.process_version == "initial-r" for r in test.initial_execution))
    test.assertTrue(all(not datetime.fromisoformat(s).microsecond
                        for row in test.initial_execution for s in (row.starts_at, row.ends_at)))

    def capture():
        wire, mapping = original.capture()
        test._bind(wire)
        bookings, schedule = aps.read_snapshot(("O",))
        test.assertFalse(bookings)
        records, revisions = test.mes.read_snapshot(("O",))
        test.assertEqual(records, test.initial_execution, "Job Card changed outside the approved transaction")
        wire["executions"] = [{k: v for k, v in asdict(r).items() if v != ""} for r in records]
        wire["revisions"].update({"schedule:O": schedule["O"], "execution:O": revisions["O"]})
        wire["snapshot_id"] = "joint-" + sha256_hex(wire)
        return wire, mapping

    fixture = Workstation(capture, ports)
    fixture.adapters = replace(fixture.adapters, schedule=aps, execution=test.mes, control=test.control, telemetry=test.fuxa)
    fixture.machine_specs = test.specs
    return fixture


def _cards(test):
    erp = test.erp
    wo = erp.document("GET", "Work Order", "O")
    sale, = erp.list("Sales Order", ["name"], [("custom_iuos_seed_key", "=", "plant:binding-test")])
    test.assertEqual((wo["docstatus"], wo["custom_iuos_plant_namespace"], wo["sales_order"]), (1, "plant", sale["name"]))
    steps = {row["operation"]: row["name"] for row in wo["operations"]}
    test.assertEqual(set(steps), {"battery", "chassis", "marriage"})
    rows = list(erp.list("Job Card", ["name"], [("work_order", "=", wo["name"])]))
    test.assertEqual(len(rows), 3)
    cards = {}
    for row in rows:
        card = erp.document("GET", "Job Card", row["name"])
        op = card["operation"]
        test.assertEqual((card["work_order"], card["operation_id"], card["docstatus"]), (wo["name"], steps[op], 0))
        test.assertFalse(card.get("time_logs") or card.get("total_completed_qty") or card.get("actual_start_date"))
        fields = ("name", "workstation", "custom_iuos_process_version", "expected_start_date", "expected_end_date",
                  "custom_iuos_unit_id", "custom_iuos_operation_instance_id", "custom_iuos_visit_index",
                  "custom_iuos_route_version", "time_required")
        projected = {k: card.get(k) or "" for k in fields}
        projected["schedule"] = [(r["from_time"], r["to_time"], r["time_in_mins"])
                                 for r in card.get("scheduled_time_logs") or ()]
        cards[op] = projected
    test.assertEqual(set(cards), set(steps))
    return cards


def empty(test):
    test.assertFalse(test.scope.bookings())
    test.assertEqual(_cards(test), test.initial_cards)


def readback(test, operations):
    bookings = test.scope.bookings()
    test.assertEqual(len(bookings), 3)
    for row in bookings:
        test.scope.check(row)
    test.assertEqual({row["operation"] for row in bookings}, {test.scope.prefix + op.operation_id for op in operations})
    docs = _cards(test)
    for op in operations:
        card = docs[op.operation_id]
        test.assertEqual(card["name"], test.initial_cards[op.operation_id]["name"])
        test.assertEqual(card["workstation"], op.resource_ids[0])
        test.assertTrue(card["custom_iuos_process_version"])
        test.assertNotEqual(card["custom_iuos_process_version"], "initial-r")
        for key in ("operation_instance_id", "unit_id", "visit_index", "route_version"):
            test.assertEqual(card["custom_iuos_" + key], getattr(op, key))
        (start, end, _), = card["schedule"]
        test.assertEqual((start, end), (card["expected_start_date"], card["expected_end_date"]))
        for actual, approved in ((start, op.starts_at), (end, op.ends_at)):
            test.assertEqual(datetime.fromisoformat(actual).replace(tzinfo=UTC), datetime.fromisoformat(approved))
    fact, = test.fixture.ports[WMS].snapshot()["inventory_reservations"]
    test.assertEqual(fact["remaining_quantity"], 1)
    sre = test.erp.document("GET", "Stock Reservation Entry", fact["reservation_id"])
    test.assertEqual((sre["voucher_type"], sre["voucher_no"], sre["voucher_detail_no"], sre["docstatus"]),
                     ("Work Order", "O", fact["value"]["material_row_id"], 1))
    test.assertEqual(test.fixture.ports[MES].snapshot()["children"]["battery-01"]["parent_unit_id"], "P")
