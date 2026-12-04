"""Opt-in disposable ERP transactions through the workstation and two independent decisions.

These tests use a private ERP clone for prerequisites, and ordinary test scheduling and
execution adapters for the final decision. The joint dispatch case also uses scoped validation APS records. No PLC or production writes.
"""

import os
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

from iuos.adapters.erpnext_binding import ERPNextBindingAdapter
from iuos.domain import sha256_hex
import json
from tests.fakes.prerequisite_site import MES, WMS
from tests.integration.native_rework_site import isolated_call, isolated_erp
from tests.integration.prereq_station import Workstation, apply_binding, exercise, join_cut, native_catalog
from tests.integration.test_native_mes_binding import PREPARE, CloneBindingGateway


def assembly_port(backend):
    isolated_call(backend, PREPARE, data=native_catalog())
    return ERPNextBindingAdapter("plant", CloneBindingGateway(backend))


def isolated_fixture(ports, *, inventory_source=None):
    def capture():
        wire = join_cut(assembly=MES in ports, warehouse=WMS in ports)
        options = {}
        if MES in ports:
            state = ports[MES].snapshot()
            apply_binding(wire, state)
            options["assembly"] = state
        if WMS in ports:
            options["inventory"] = inventory_source(wire)
        wire["snapshot_id"] = "site-" + sha256_hex(wire)
        return wire, options
    return Workstation(capture, ports)


def stock_port(backend, *, job_cards=False):
    from iuos.adapters.erpnext_reservation import ERPNextReservationAdapter
    from tests.integration.test_native_sre import CloneReservationGateway, setup_reservation

    query = """
names = frappe.get_all("Sales Order", filters={"custom_iuos_seed_key": "plant:binding-test",
                       "custom_iuos_plant_namespace": "plant", "custom_iuos_order_id": "O", "docstatus": 1}, pluck="name")
name, = names
print("IUOS_SALES=" + json.dumps(name))
"""
    line, = [r for r in isolated_call(backend, query).decode().splitlines() if r.startswith("IUOS_SALES=")]
    payload = setup_reservation(backend, json.loads(line.partition("=")[2]), job_cards=job_cards)
    port = ERPNextReservationAdapter("plant", CloneReservationGateway(backend))
    return port, lambda wire: project_stock(wire, port.snapshot(), payload)


def project_stock(wire, state, value):
    key = "inventory:" + "/".join(value[field] for field in ("warehouse_id", "material_id", "lot_id"))
    if any(wire["revisions"].get(k, v) != v for k, v in state["revisions"].items()):
        raise ValueError("The two native services disagree on the parent revision")
    wire["revisions"].update(state["revisions"])
    facts = wire["inventory_reservations"] = state["inventory_reservations"]
    row = state["lots"][key]
    if len(facts) > 1 or value["quantity"] != 1 or row["on_hand"] < 1:
        raise ValueError("Expected a single posted lot")
    if facts:
        fact, = facts
        if fact["value"] != value or fact["remaining_quantity"] != 1 or row["reserved"] < 1:
            raise ValueError("Reservation must remain exact and outstanding")
    elif row["available"] < 1:
        raise ValueError("No free quantity in the selected lot")
    material, warehouse, uom = value["material_id"], value["warehouse_id"], value["stock_uom"]
    demand, = wire["materials"]["requirements"]
    demand.update(item_id=material, allowed_warehouse_ids=[warehouse], stock_uom=uom, demand_id=value["demand_id"])
    supply, = wire["materials"]["supplies"]
    supply.update(item_id=material, warehouse_id=warehouse, stock_uom=uom, source_doc=value["material_row_id"])
    if facts:
        # Publish the order's exclusive slice exactly once. No free remainder is exposed to this isolated order.
        supply.update(order_id=value["order_id"], operation_id=value["operation_id"])
    mapping = {k: value[k] for k in ("lot_id", "material_row_id", "stock_uom")}
    return {(value["order_id"], value["operation_instance_id"], value["demand_id"], supply["supply_id"]): mapping}


class LostAcknowledgement:
    """A committed action disappears from the client until a new ledger lookup is authorized."""

    def __init__(self, port):
        self.port, self.offline, self.calls = port, False, 0

    def commit(self, body):
        self.calls += 1
        self.port.commit(body)
        self.offline = True
        raise TimeoutError("Committed reply lost")

    def lookup(self, key):
        return None if self.offline else self.port.lookup(key)

    def __getattr__(self, name):
        return getattr(self.port, name)


def _probe_recovery(test, fixture, target):
    port = fixture.ports[target]
    fixture.ports[target] = lost = LostAcknowledgement(port)
    original, _ = fixture.capture()
    with TemporaryDirectory() as folder:
        with fixture.open(folder) as station:
            staged = fixture.stage()
            failed = station.decide(staged["approval_id"], True, "operator")
            test.assertEqual(failed["status"], "recovery_required", (failed["decision_note"], lost.calls, lost.offline))
            test.assertFalse(fixture.adapters.schedule.records)
        with fixture.open(folder) as station:
            with test.assertRaises(RuntimeError):
                station.stage("recover", tx_id=failed["tx_id"])
            lost.offline = False
            try:
                review = station.stage("recover", tx_id=failed["tx_id"])
            except RuntimeError:
                # Read-only in-process diagnosis retains the server exception without exposing it on HTTP.
                c = fixture.runtime.coordinator
                c.prerequisites.review_recovery(c, c.wal_store.get_transaction(failed["tx_id"]))
                raise
            test.assertTrue(review["record_reconciliation"]["prerequisite_recovery"])
            outcome = station.decide(review["approval_id"], True, "operator")
            test.assertEqual(outcome["status"], "rolled_back")
            test.assertFalse(fixture.runtime.wal_store.scan_inflight())
            test.assertFalse(fixture.adapters.execution.records)
    test.assertEqual(lost.calls, 1)
    fixture.ports[target] = port
    restored, _ = fixture.capture()
    for key in ("assemblies", "assembly_bindings", "inventory_reservations"):
        test.assertEqual(restored.get(key), original.get(key))
    test.assertNotEqual(restored["revisions"], original["revisions"])
    return failed["tx_id"], review["approval_id"]


def recover_then_dispatch(test, fixture, target):
    from tests.integration.prerequisite_qualification import qualified
    with qualified(test, fixture, target):
        exercise(test, fixture, restart=True)


@skipUnless(os.environ.get("IUOS_RUN_ISOLATED_PREREQ_STATION") == "1", "disposable ERP probe disabled")
class NativePrerequisiteStation(TestCase):
    def test_end_to_end_with_isolated_real_aps_and_mes_dispatch(self):
        from tests.integration.prereq_dispatch_native import exercise_native_dispatch
        exercise_native_dispatch(self)

    def test_isolated_assembly_recovery_and_fresh_dispatch_decision(self):
        with isolated_erp(with_backend=True) as (_, backend):
            port = assembly_port(backend)
            fixture = isolated_fixture({MES: port})
            recover_then_dispatch(self, fixture, MES)
            state = port.snapshot()
            self.assertEqual(state["children"]["battery-01"]["parent_unit_id"], "P")
            self.assertTrue(state["assemblies"][0]["kitting_ready"])

    def test_isolated_reservation_recovery_and_fresh_dispatch_decision(self):
        with isolated_erp(with_backend=True) as (_, backend):
            assembly_port(backend)
            port, source = stock_port(backend)
            fixture = isolated_fixture({WMS: port}, inventory_source=source)
            recover_then_dispatch(self, fixture, WMS)
            fact, = port.snapshot()["inventory_reservations"]
            self.assertEqual(fact["remaining_quantity"], 1)

    def test_combined_warehouse_then_mes_unknown_recovery_and_two_decisions(self):
        with isolated_erp(with_backend=True) as (_, backend):
            mes = assembly_port(backend)
            wms, source = stock_port(backend)
            fixture = isolated_fixture({WMS: wms, MES: mes}, inventory_source=source)
            recover_then_dispatch(self, fixture, MES)
            fact, = wms.snapshot()["inventory_reservations"]
            self.assertEqual(fact["remaining_quantity"], 1)
            self.assertEqual(mes.snapshot()["children"]["battery-01"]["parent_unit_id"], "P")
