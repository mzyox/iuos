"""Opt-in two-decision workstation test. Real frePPLe and disposable ERPNext dispatch."""

from dataclasses import replace
from datetime import datetime
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

from iuos.adapters.erpnext_dispatch import DOCTYPE, ERPNextDispatchAdapter
from iuos.adapters.shift_erp import erp_client
from iuos.domain import sha256_hex
from tests.fakes.coverage_cases import FLOW
from tests.fakes.prerequisite_site import MES, WMS
from tests.integration.native_rework_site import isolated_erp
from tests.integration.prereq_dispatch_aps import scoped_schedule
from tests.integration.prereq_station import Workstation
from tests.integration.test_native_prereq_station import assembly_port, isolated_fixture, stock_port
from tests.integration import test_native_southbound_conformance as conformance


def _fixture(test, backend, aps, mes):
    assembly = assembly_port(backend)
    stock, inventory = stock_port(backend)
    ports = {WMS: stock, MES: assembly}
    original = isolated_fixture(ports, inventory_source=inventory)

    def capture():
        wire, mapping = original.capture()
        wire["plant"]["planning_model"] = FLOW
        for domain, port in (("schedule", aps), ("execution", mes)):
            records, revisions = port.read_snapshot(("O",))
            test.assertFalse(records, "Only a new, empty dispatch scope is admitted")
            wire["revisions"][domain + ":O"] = revisions["O"]
        wire["snapshot_id"] = "joint-" + sha256_hex(wire)
        return wire, mapping

    fixture = Workstation(capture, ports, model=FLOW)
    fixture.adapters = replace(fixture.adapters, schedule=aps, execution=mes, control=None, telemetry=None)
    return fixture


def _empty(test, scope, mes):
    test.assertFalse(scope.bookings())
    test.assertFalse(mes.read_executions(("O",)))


def _decide(test, fixture, scope, mes):
    with TemporaryDirectory() as folder:
        with fixture.open(folder) as station:
            prepared = fixture.stage()
            aid = prepared["approval_id"]
            test.assertEqual(station.review(aid)["status"], "pending")
            _empty(test, scope, mes)
            approved = station.decide(aid, True, "operator")
            test.assertEqual(approved["status"], "committed", approved["decision_note"])
            test.assertFalse(approved["receipts"])
            _empty(test, scope, mes)
            first = fixture.runtime.wal_store.get_transaction(approved["tx_id"])
            test.assertEqual([step.adapter for step in first.steps], [WMS, MES])
        with fixture.open(folder) as station:
            test.assertEqual(station.review(aid)["status"], "committed")
            second = station.stage("dispatch", approval_id=aid)
            test.assertEqual(second["record_reconciliation"]["prerequisite"], aid)
            test.assertNotEqual(second["approval_id"], aid)
            test.assertNotEqual(second["snapshot_id"], prepared["snapshot_id"])
            ticket = fixture.runtime.coordinator.get_ticket(second["approval_id"])
            test.assertFalse(ticket.structured_text)
            scope.allow(ticket.operations)
            _empty(test, scope, mes)
            outcome = station.decide(ticket.approval_id, True, "operator")
            test.assertEqual(outcome["status"], "committed", outcome["decision_note"])
            test.assertEqual([row["adapter"] for row in outcome["receipts"]], ["schedule", "execution"])
            test.assertFalse(fixture.runtime.wal_store.scan_inflight())
            return ticket.operations


def _readback(test, scope, erp, operations, fixture):
    bookings = scope.bookings()
    test.assertEqual(len(bookings), 3)
    for row in bookings:
        scope.check(row)
    test.assertEqual({r["operation"] for r in bookings}, {scope.prefix + op.operation_id for op in operations})
    docs = list(erp.list(DOCTYPE, ["*"], [("plant_namespace", "=", "plant"), ("order_id", "=", "O")]))
    test.assertEqual(len(docs), 3)
    sale, = erp.list("Sales Order", ["name"], [("custom_iuos_seed_key", "=", "plant:binding-test")])
    for op in operations:
        doc, = [r for r in docs if r["operation_instance_id"] == op.operation_instance_id]
        test.assertEqual(doc["sales_order"], sale["name"])
        test.assertEqual((doc["state"], doc["completed_quantity"], doc["resource_id"]),
                         ("scheduled", 0, op.resource_ids[0]))
        for key in ("operation_id", "unit_id", "visit_index", "route_version"):
            test.assertEqual(doc[key], getattr(op, key))
        for key in ("starts_at", "ends_at"):
            test.assertEqual(datetime.fromisoformat(doc[key]), datetime.fromisoformat(getattr(op, key)))
    fact, = fixture.ports[WMS].snapshot()["inventory_reservations"]
    test.assertEqual(fact["remaining_quantity"], 1)
    test.assertEqual(fixture.ports[MES].snapshot()["children"]["battery-01"]["parent_unit_id"], "P")


def exercise_native_dispatch(test):
    root = next(d for d in Path(__file__).resolve().parents if (d / "iuos.toml").is_file())
    site = conformance.NativeSouthboundConformance()
    site.connect(root / "iuos.toml", "plant.default.automotive")
    test.assertEqual(site.credentials["frepple"]["base_url"], "http://127.0.0.1:38085")
    before = site.evidence()
    try:
        with isolated_erp(with_backend=True) as (url, backend), scoped_schedule(site) as (scope, aps):
            test.assertTrue(url.startswith("http://127.0.0.1:") and url != "http://127.0.0.1:38080")
            credentials = dict(site.credentials["erpnext"], base_url=url)
            erp = erp_client({"site_host": "frontend"}, credentials)
            mes = ERPNextDispatchAdapter(**credentials, plant_namespace="plant", site_host="frontend")
            fixture = _fixture(test, backend, aps, mes)
            operations = _decide(test, fixture, scope, mes)
            _readback(test, scope, erp, operations, fixture)
    finally:
        test.assertEqual(before, site.evidence(), "Native validation baseline changed after owned fixture teardown")


@skipUnless(os.environ.get("IUOS_RUN_ISOLATED_PREREQ_STATION") == "1", "disposable ERP probe disabled")
class NativeJointDispatch(TestCase):
    def test_prerequisites_then_native_schedule_and_execution(self):
        exercise_native_dispatch(self)
