"""Submitted BOM routing, controlled on-hand balances and unreceived stock."""

from unittest import TestCase

from iuos.adapters.erpnext_capp import ERPNextCappAdapter, _process
from iuos.adapters.erpnext_inventory import ERPNextInventoryAdapter
from iuos.adapters.erpnext_order import ERPNextOrderAdapter
from iuos.adapters.http_client import AdapterError, OptimisticLockError
from iuos.domain import ExecutionRecord, MaterialDemand
from tests.unit.test_adapters import BOMS, MemoryHttp, ORDERS, ORIGIN, PING


ANCHOR = "2026-12-03T08:00:00+08:00"
ZONE = "Asia/Shanghai"
PO = "/api/resource/Purchase Order"
BIN = "/api/resource/Bin"


class StockSite:
    def __init__(self):
        self.bom = dict(name="B", docstatus=1, modified="1", quantity=2, operations=[
            dict(operation="first", sequence_id=1, time_in_mins="1.25"),
            dict(operation="last", sequence_id=2, time_in_mins="0.5", custom_iuos_min_lag_s=3)],
            items=[dict(item_code="part", stock_qty=2), dict(item_code="part", stock_qty=2, operation="last")])
        self.jobs = [dict(name=k, production_item="output", bom_no="B", qty=1, docstatus=1, status="Not Started",
                          custom_iuos_due_s=600, custom_iuos_plant_namespace="scope", wip_warehouse="work",
                          required_items=[dict(item_code="part", required_qty=2, source_warehouse="source")])
                     for k in ("one", "two")]
        self.bins = [dict(name="b1", item_code="part", warehouse="source", actual_qty=7, reserved_qty=1,
                          reserved_qty_for_production=5, reserved_qty_for_sub_contract=1, reserved_qty_for_transfer=1),
                     dict(name="b2", item_code="part", warehouse="work", actual_qty=0),
                     dict(name="b3", item_code="part", warehouse="isolation", actual_qty=90)]
        self.po = dict(name="po", docstatus=1, status="To Receive", items=[
            dict(name="L", item_code="part", qty=4, received_qty=1, schedule_date="2026-12-04", warehouse="source"),
            dict(name="X", item_code="part", qty=12, received_qty=0, schedule_date="2026-12-04", warehouse="isolation")])
        self.http = MemoryHttp({
            ("GET", PING): {"message": "pong"}, ("GET", ORDERS): {"data": self.jobs},
            ("GET", BOMS): {"data": [self.bom]}, ("GET", BOMS + "/B"): {"data": self.bom},
            ("GET", BIN): {"data": self.bins}, ("GET", PO): {"data": [self.po]},
            ("GET", PO + "/po"): {"data": self.po},
            **{("GET", ORDERS + "/" + row["name"]): {"data": row} for row in self.jobs},
        })
        self.order = ERPNextOrderAdapter(ORIGIN, plant_namespace="scope", transport=self.http)
        self.capp = ERPNextCappAdapter(ORIGIN, transport=self.http)
        self.inventory = ERPNextInventoryAdapter(ORIGIN, source_warehouses=("source",),
                                                  wip_warehouse="work", transport=self.http)

    def args(self, keys=None, actuals=None):
        orders = {o.order_id: o for o in self.order.read_orders(keys)}
        return orders, {"B": self.capp.read_processes()[0]}, actuals or {}, ANCHOR, ZONE

    def read(self, keys=None, actuals=None):
        return self.inventory.read_snapshot(*self.args(keys, actuals))


class StockTests(TestCase):
    def setUp(self):
        self.site = StockSite()

    def test_automatic_operation_description_is_not_a_required_skill(self):
        row = self.site.bom["operations"][0]
        row["description"] = row["operation"]
        self.assertFalse(_process(self.site.bom).operations[0].required_capabilities)
        row["custom_iuos_capabilities"] = row["operation"]
        self.assertEqual(_process(self.site.bom).operations[0].required_capabilities, {row["operation"]})

    def test_seconds_components_and_batch_size(self):
        process = self.site.capp.read_processes()[0]
        first, last = process.operations
        self.assertEqual((first.duration_s, last.duration_s, last.min_lag_s), (75, 30, 3))
        self.assertEqual(last.predecessor_ids, ("first",))
        self.site.jobs[0]["qty"] = 3
        stock, _ = self.site.read(["one"])
        self.assertEqual(stock.requirements, (MaterialDemand("one", "first", "part", 3, warehouse="source"),
                                              MaterialDemand("one", "last", "part", 3, warehouse="source")))
        for invalid in [0, -1, "NaN", "1.0001", "foo", None]:
            with self.subTest(value=invalid), self.assertRaises(AdapterError):
                self.site.bom["operations"][0]["time_in_mins"] = invalid
                _process(self.site.bom)

    def test_external_reservation_only_and_warehouse_exclusion(self):
        stock, _ = self.site.read()
        opening, receipt = stock.supplies
        # 7 physical - 1 sales - 1 subcontract - 1 transfer - (5 production - 4 own).
        self.assertEqual(opening.quantity, 3)
        self.assertEqual((receipt.source_doc, receipt.quantity, receipt.available_s), ("po", 3, 16 * 3600))
        self.assertEqual(self.site.read(["one"])[0].supplies[0].quantity, 1)
        self.site.bins[-1]["actual_qty"] += 900
        self.assertEqual(self.site.read()[0], stock)

    def test_receipt_converts_pending_quantity_and_changes_version(self):
        stock, version = self.site.read()
        self.site.bins[0]["actual_qty"] += 3
        self.site.po["items"][0]["received_qty"] = 4
        updated, current = self.site.read()
        self.assertEqual(len(updated.supplies), 1)
        self.assertEqual(updated.supplies[0].quantity, sum(batch.quantity for batch in stock.supplies))
        self.assertNotEqual(current, version)
        self.site.bins[0]["actual_qty"] -= 1
        self.assertNotEqual(self.site.read()[1], current)

    def test_pending_status_and_time_filters(self):
        self.site.po["items"][0]["custom_iuos_available_at"] = "2026-12-03T08:00:03.100"
        self.assertEqual(self.site.read()[0].supplies[-1].available_s, 4)
        for status in ("Stopped", "Closed", "Completed", "On Hold", "Cancelled"):
            self.site.po["status"] = status
            self.assertEqual(len(self.site.read()[0].supplies), 1)
        self.site.po.update(status="Draft", docstatus=0)
        self.assertEqual(len(self.site.read()[0].supplies), 1)

    def test_wip_is_dedicated_and_already_consumed_stock_not_issued_twice(self):
        site = self.site
        site.bins[0].update(actual_qty=6, reserved_qty_for_production=4)
        site.bins[1]["actual_qty"] = 7  # only one transferred unit is ours
        row = site.jobs[0]["required_items"][0]
        row["transferred_qty"] = 1
        locked = {"jc": ExecutionRecord("jc", "one", "first", "completed", 1)}
        stock, _ = site.read(actuals=locked)
        self.assertEqual(stock.supplies[0].quantity, 2)
        self.assertEqual(len(stock.requirements), 4)
        self.assertIn(MaterialDemand("one", "first", "part", 1, warehouse="work"), stock.requirements)
        self.assertNotIn(MaterialDemand("one", "first", "part", 1, warehouse="source"), stock.requirements)
        self.assertIn(MaterialDemand("two", "first", "part", 1, warehouse="source"), stock.requirements)
        row["consumed_qty"] = 1
        site.bins[1]["actual_qty"] -= 1
        after = site.read(actuals=locked)[0]
        self.assertEqual(after.requirements, tuple(r for r in stock.requirements if r.warehouse == "source"))
        for snapshot in (stock, after):
            wip_balance = sum(r.quantity for r in snapshot.supplies if r.warehouse == "work")
            claimed = sum(r.quantity for r in snapshot.requirements if r.warehouse == "work")
            self.assertEqual(wip_balance - claimed, 6)
            self.assertEqual([r for r in snapshot.supplies if r.warehouse == "source"],
                             [r for r in stock.supplies if r.warehouse == "source"])
        site.bins[1]["actual_qty"] = 0
        row["consumed_qty"] = 0
        self.assertEqual(len(site.read(actuals=locked)[0].requirements), 4)

    def test_cancelled_foreign_and_changed_inputs_fail_closed(self):
        args = self.site.args()
        self.site.jobs[0]["docstatus"] = 2
        self.site.jobs[1]["custom_iuos_plant_namespace"] = "foreign"
        self.assertEqual(self.site.order.read_orders(), ())
        with self.assertRaises(OptimisticLockError):
            self.site.inventory.read_snapshot(*args)
        self.site.bom["docstatus"] = 2
        self.assertEqual(self.site.capp.read_processes(), ())

    def test_concurrent_bin_movement_between_po_and_stock_reads_is_rejected(self):
        def submit_receipt(query, body):
            self.site.bins[0]["actual_qty"] += 1
            return {"data": self.site.po}
        self.site.http.routes["GET", PO + "/po"] = submit_receipt
        with self.assertRaises(OptimisticLockError):
            self.site.read()

    def test_skip_transfer_and_own_hard_reservation_are_not_external(self):
        self.site.jobs[0]["skip_transfer"] = 1
        self.site.jobs[0]["required_items"][0].update(consumed_qty=1, stock_reserved_qty=1)
        self.site.bins[0].update(reserved_qty_for_production=4, reserved_stock=5)
        stock, _ = self.site.read()
        self.assertEqual(stock.supplies[0].quantity, 3)
        self.assertEqual(len(stock.requirements), 3)
        self.site.jobs[0]["required_items"][0]["stock_reserved_qty"] = 0
        self.assertEqual(self.site.read()[0].supplies[0].quantity, 2)

    def test_consumption_stays_on_bom_operation_and_return_does_not_erase_demand(self):
        row = self.site.jobs[0]["required_items"][0]
        row.update(operation="last", transferred_qty=1, consumed_qty=1)
        demand = self.site.read()[0].requirements
        self.assertIn(MaterialDemand("one", "first", "part", 1, warehouse="source"), demand)
        self.assertNotIn(MaterialDemand("one", "last", "part", 1, warehouse="source"), demand)
        row["returned_qty"] = 1
        self.assertEqual(len(self.site.read()[0].requirements), 4)
