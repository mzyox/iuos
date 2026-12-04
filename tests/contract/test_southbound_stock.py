"""Protocol warehouse arithmetic above submitted Work Orders, Bins and open POs."""

from types import SimpleNamespace
from unittest import TestCase

from tests.unit.test_erp_inventory import StockSite


class WireStockContract(TestCase):
    def test_bound_wip_cannot_satisfy_two_source_warehouse_demands(self):
        from southbound_bridge.stock import native_stock
        from iuos.adapters.erpnext_inventory import ERPNextInventoryAdapter
        from tests.unit.test_erp_inventory import ORIGIN

        site = StockSite()
        site.inventory = ERPNextInventoryAdapter(ORIGIN, source_warehouses=["source", "second"],
                                                wip_warehouse="work", transport=site.http)
        site.jobs[1]["required_items"][0]["source_warehouse"] = "second"
        for order in site.jobs:
            order["required_items"][0].update(transferred_qty=1, stock_uom="Nos")
        site.bins[1]["actual_qty"] = 1
        site.bins[0]["reserved_qty"] = 20
        orders, processes, _, anchor, zone = site.args()
        graph = SimpleNamespace(orders=orders, processes=processes, executions={}, shared_executions={},
                                planning=SimpleNamespace(shift_started_at=anchor, plant_timezone=zone))
        wire = native_stock(site.inventory, graph, {"quarantine_warehouses": ["isolation"]})
        rows = {r["supply_id"]: r for r in wire["supplies"]}
        self.assertGreater(rows["Bin/b1"]["reserved"], rows["Bin/b1"]["on_hand"])
        self.assertEqual(rows["Bin/b1"]["available"], 0)
        self.assertEqual(rows["Bin/b2"]["issued_unconsumed"], 1)
        self.assertEqual(rows["Bin/b3"]["available"], 0)
        self.assertEqual(rows["po/L"]["incoming_quantity"], 3)
        self.assertEqual(rows["po/L"]["on_hand"], 0)
        needs = wire["requirements"]
        self.assertEqual(sum(r["satisfied_quantity"] for r in needs), 1)
        self.assertEqual(sum(r["gross_quantity"] for r in needs), 4)
        self.assertEqual({(r["order_id"], tuple(r["allowed_warehouse_ids"])) for r in needs},
                         {("one", ("source",)), ("two", ("second",))})
        site.po["items"][0]["received_qty"] = 4
        wire = native_stock(site.inventory, graph, {})
        self.assertNotIn("po/L", {r["supply_id"] for r in wire["supplies"]})
