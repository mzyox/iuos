"""Reusable read-port contract for both memory and ERPNext HTTP inputs."""

from dataclasses import replace
from unittest import TestCase

from iuos.adapters.http_client import HttpResponse
from iuos.domain import AdapterHealth, MaterialDemand, MaterialSupply, TimePhasedMaterials, WorkOrder, sha256_hex
from tests.fakes.industrial import FakeOrderPort
from tests.unit.test_adapters import PING
from tests.unit.test_erp_inventory import ANCHOR, ZONE, StockSite


class FakeInventoryPort:
    def __init__(self):
        self.online = True
        self.quantity = 3
        self.in_transit = 3

    def health(self):
        return AdapterHealth(self.online)

    def read_snapshot(self, orders, processes, executions, shift_started_at, plant_timezone):
        requirements = tuple(MaterialDemand(key, op, "part", 1) for key in orders for op in ("first", "last"))
        batches = (MaterialSupply("on_hand", "part", 0, self.quantity, "Bin"),
                   MaterialSupply("delivery", "part", 57600, self.in_transit, "po")) if orders else ()
        materials = TimePhasedMaterials(requirements, batches)
        return materials, {"inventory:stock": sha256_hex(materials)}

    def read_versions(self, *args):
        return self.read_snapshot(*args)[1]


class InputConformance:
    """Implement setUp, disconnect, amend_order, consume and delay_receipt for a new transport."""

    def test_read_port_health_and_outage(self):
        for port in (self.order, self.inventory):
            self.assertTrue(port.health().ready)
        self.disconnect()
        for port in (self.order, self.inventory):
            self.assertFalse(port.health().ready)

    def test_orders_are_filtered_and_versions_are_scoped(self):
        self.assertEqual(self.order.read_orders([]), ())
        self.assertEqual(self.order.read_versions([]), {})
        self.assertEqual(self.order.read_orders(["nonexistent"]), ())
        rows, versions = self.order.read_snapshot(["one"])
        self.assertEqual([o.order_id for o in rows], ["one"])
        self.assertEqual(set(versions), {"one"})
        self.assertEqual(self.order.read_versions(["one"]), versions)
        second = self.order.read_versions(["two"])
        self.amend_order()
        self.assertNotEqual(self.order.read_versions(["one"]), versions)
        self.assertEqual(self.order.read_versions(["two"]), second)

    def test_empty_input_scope_has_no_foreign_materials(self):
        self.assertEqual(self.inventory.read_snapshot({}, {}, {}, ANCHOR, ZONE)[0], TimePhasedMaterials())
        orders, processes, *_ = self.inputs
        stock, _ = self.inventory.read_snapshot({"one": orders["one"]}, processes, {}, ANCHOR, ZONE)
        self.assertEqual({row.order_id for row in stock.requirements}, {"one"})

    def test_deterministic_batch_and_sensitive_inventory_version(self):
        materials, versions = self.inventory.read_snapshot(*self.inputs)
        self.assertEqual(len(materials.requirements), 4)
        self.assertEqual([s.quantity for s in materials.supplies], [3, 3])
        self.assertEqual(materials.supplies[1].source_doc, "po")
        self.assertTrue(versions)
        self.assertEqual(self.inventory.read_versions(*self.inputs), versions)
        self.consume()
        changed, current = self.inventory.read_snapshot(*self.inputs)
        self.assertNotEqual(current, versions)
        self.assertEqual(changed.supplies[0].quantity, 2)
        self.assertEqual(self.inventory.read_versions(*self.inputs), current)
        self.delay_receipt()
        self.assertNotEqual(self.inventory.read_versions(*self.inputs), current)


class MemoryInputs(InputConformance, TestCase):
    def setUp(self):
        self.order = FakeOrderPort([WorkOrder(k, "output", 1, "B", "", due_s=600) for k in ("one", "two")])
        self.inventory = FakeInventoryPort()
        self.inputs = self.order.orders, {}, {}, ANCHOR, ZONE

    def disconnect(self):
        self.order.online = self.inventory.online = False

    def amend_order(self):
        self.order.orders["one"] = replace(self.order.orders["one"], due_s=599)

    def consume(self):
        self.inventory.quantity -= 1

    def delay_receipt(self):
        self.inventory.in_transit -= 1


class HttpInputs(InputConformance, TestCase):
    def setUp(self):
        self.site = StockSite()
        self.order, self.inventory = self.site.order, self.site.inventory
        self.inputs = self.site.args()

    def disconnect(self):
        self.site.http.routes["GET", PING] = HttpResponse(503, b"", {})

    def amend_order(self):
        self.site.jobs[0]["custom_iuos_due_s"] -= 1

    def consume(self):
        self.site.bins[0]["actual_qty"] -= 1

    def delay_receipt(self):
        self.site.po["items"][0]["schedule_date"] = "2026-12-05"

    def test_empty_scope_does_not_even_contact_native_services(self):
        self.site.http.calls.clear()
        self.order.read_snapshot([])
        self.inventory.read_snapshot({}, {}, {}, ANCHOR, ZONE)
        self.assertEqual(self.site.http.calls, [])
