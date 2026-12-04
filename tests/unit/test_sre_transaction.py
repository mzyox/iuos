"""Exercise site-local CAS, ownership and event ledger with transaction-bound stock doubles."""

from importlib import import_module
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from iuos.adapters.erpnext_reservation import ERPNextReservationAdapter
from tests.fakes.assembly_site import site


class ReservationTransaction(TestCase):
    def setUp(self):
        self.site = site()
        self.addCleanup(self.site.db.connection.close)
        self.site.conf.update(iuos_reservation_plants=["plant"])
        self.site.roles.extend(["Stock Manager", "System Manager"])
        self.site.db.connection.executescript("""
        CREATE TABLE iuos_sre_mapping(scope TEXT PRIMARY KEY, plant TEXT, material_row TEXT UNIQUE,
            mapping TEXT, epoch INTEGER DEFAULT 0, active_key TEXT);
        CREATE TABLE iuos_sre_event(plant TEXT, event_id TEXT, payload_hash TEXT, receipt TEXT,
            PRIMARY KEY(plant,event_id));
        CREATE TABLE stock(name TEXT PRIMARY KEY);
        """)
        root = Path(__file__).resolve().parents[2]
        self.enterContext(patch.object(sys, "path", [str(root / "deploy/frappe_app"), *sys.path]))
        native = SimpleNamespace(inspect=self.inspect, change=self.change)
        self.enterContext(patch.dict(sys.modules, {"frappe": self.site, "iuos_mes.reservation_native": native}))
        package = import_module("iuos_mes")
        for name in ("reservation_store", "assembly_store"):
            self.enterContext(patch.object(package, name, import_module("iuos_mes." + name), create=True))
        self.enterContext(patch.object(package, "reservation_native", native, create=True))
        self.service = import_module("iuos_mes.reservation_authority")
        self.store = self.service.store
        self.enterContext(patch.object(self.store, "lock_scope"))
        self.client = ERPNextReservationAdapter("plant", self.service)
        self.value = dict(order_id="O", unit_id="P", operation_id="marriage", operation_instance_id="marriage/P",
                          visit_index=1, route_version="r", quantity=1, demand_id="need-1", material_row_id="row",
                          material_id="raw", warehouse_id="WH", lot_id="one", stock_uom="Nos")
        self.service.provision("plant", [dict(value=self.value, sales_order="SO", work_order="WO")])
        self.request = dict(plant_namespace="plant", target="inventory_reservation", snapshot_id="view",
                            payload=self.value, expected_revisions=self.client.snapshot()["revisions"], idempotency_key="key")

    def inspect(self, plant, row, lock=False):
        names = self.site.db.sql("SELECT name FROM stock")
        doc = SimpleNamespace(name=names[0][0]) if names else None
        rev = {"order:O": "v", "inventory:WH/raw/one": str(row["epoch"]) + str(names)}
        return rev, dict(on_hand=1, available=int(not names), reserved=len(names), blocked=0), doc, "WO"

    def change(self, wo, value, existing=None):
        if existing:
            self.site.db.sql("DELETE FROM stock WHERE name=%s", (existing.name,))
        else:
            self.site.db.sql("INSERT INTO stock VALUES ('SRE-1')")
        return "SRE-1"

    def test_replay_unknown_keys_conflicts_and_conditional_cancel(self):
        first = self.client.commit(self.request)
        self.assertEqual(first, self.client.commit(self.request))
        self.assertEqual(first, self.client.lookup("key"))
        self.assertEqual(len(self.client.readback(first)["inventory_reservations"]), 1)
        for change in (dict(snapshot_id="different"), dict(idempotency_key="stale"),
                       dict(idempotency_key="reuse", expected_revisions=self.client.snapshot()["revisions"])):
            with self.assertRaises(ValueError):
                self.client.commit(dict(self.request, **change))
        with self.assertRaises(ValueError):
            self.client.compensate("unknown", "undo")
        undo = self.client.compensate("key", "undo")
        self.assertEqual(undo, self.client.compensate("key", "undo"))
        self.assertFalse(self.client.readback(undo)["inventory_reservations"])
        with self.assertRaises(ValueError):
            self.client.commit(dict(self.request, idempotency_key="stale-after-undo"))

    def test_preexisting_native_lock_is_reused_and_preserved(self):
        self.site.db.sql("INSERT INTO stock VALUES ('outside')")
        self.request["expected_revisions"] = self.client.snapshot()["revisions"]
        first = self.client.commit(self.request)
        self.assertFalse(first["created"])
        self.assertEqual(first["reservation_id"], "outside")
        undo = self.client.compensate("key", "undo")
        self.assertEqual(self.client.readback(undo)["inventory_reservations"][0]["reservation_id"], "outside")

    def test_event_failure_rolls_back_stock_and_mapping(self):
        with patch.object(self.store, "record", side_effect=RuntimeError("ledger unavailable")):
            with self.assertRaises(RuntimeError):
                self.client.commit(self.request)
        self.assertIsNone(self.client.lookup("key"))
        self.assertEqual(self.client.snapshot()["revisions"], self.request["expected_revisions"])
        self.assertTrue(self.client.commit(self.request)["created"])

    def test_changed_native_document_blocks_reversal(self):
        self.client.commit(self.request)
        self.site.db.sql("UPDATE stock SET name='changed'")
        with self.assertRaises(ValueError):
            self.client.compensate("key", "undo")
        self.assertIsNone(self.client.lookup("undo"))
        self.assertEqual(self.site.db.sql("SELECT name FROM stock"), [("changed",)])

    def test_disabled_site_or_missing_role_rejected(self):
        self.site.roles.remove("Stock Manager")
        with self.assertRaises(PermissionError):
            self.client.commit(self.request)
        self.site.roles.append("Stock Manager")
        self.site.conf.clear()
        with self.assertRaises(PermissionError):
            self.client.snapshot()

