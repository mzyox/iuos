"""Check warehouse-specific supply and competing WIP claims on the native validation stack."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
from unittest import TestCase, skipUnless

from deploy.bootstrap import seed_discrete as docs
from deploy.bootstrap.seed_config import load_seed_config
from iuos.adapters.shift_erp import erp_client
from iuos.app.config import load_config
from tests.integration import test_native_erp_closed_loop as closed
from tests.integration import test_native_stack_e2e as native

TRANSFER = "Material Transfer for Manufacture"
MAKE_TRANSFER = "/api/method/erpnext.manufacturing.doctype.work_order.work_order.make_stock_entry"


def _source(data, warehouse):
    return {**data, "warehouses": {**data["warehouses"], "raw": warehouse}}


def _reset(erp, aps):
    # Transfer entries reference their work orders. Reverse movements in posting
    # order (newest first) before the regular fixture cancels the work orders.
    filters = [(docs.KEY, "=", docs.PLANT), ("company", "=", docs.COMPANY), ("docstatus", "<", 2)]
    entries = list(erp.list("Stock Entry", ["name", "creation", "docstatus", "purpose", docs.KEY], filters))
    for row in sorted(entries, key=lambda entry: entry["creation"], reverse=True):
        if row[docs.KEY] != docs.PLANT:
            raise ValueError("Stock entry belongs to another plant")
        if row["purpose"] in (TRANSFER, "Material Issue"):
            docs._retire(erp, "Stock Entry", row)
    docs.reset_plant(erp, aps)
    print("Multi-warehouse reset verified, no active transactions or warehouse balances")


@skipUnless(os.environ.get("IUOS_RUN_MULTIWAREHOUSE") == "1", "requires the dedicated validation stack")
class MultiWarehouse(TestCase):
    erp_user = closed.NativeClosedLoop.erp_user
    stamp = closed.NativeClosedLoop.stamp
    report = closed.NativeClosedLoop.report
    prove = closed.NativeClosedLoop.prove
    dispatch = closed.NativeClosedLoop.dispatch

    def setUp(self):
        self.config_path = Path(os.environ.get("IUOS_NATIVE_INTEGRATION_CONFIG", closed.ROOT / "iuos.toml"))
        config, credentials = load_seed_config(self.config_path)
        project = config["runtime"]["compose_project"]
        self.assertEqual(project, "iuos-auto-validation")
        self.erp = erp_client(config["erpnext"], credentials["erpnext"])
        now = datetime.now(UTC)
        self.anchor = (now - timedelta(hours=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        self.aps = credentials["frepple"]
        docs._schema(self.erp)
        _reset(self.erp, self.aps)
        self.addCleanup(_reset, self.erp, self.aps)
        self.data = docs._masters(self.erp)
        wh = self.data["warehouses"]
        self.a, self.b, self.wip = wh["raw"], wh["other"], wh["wip"]
        self.data["bom"] = docs._bom(self.erp)
        docs._stock(self.erp, self.data, 2, incoming=True)
        self.orders = [docs._order(self.erp, _source(self.data, warehouse), self.anchor, number)
                       for number, warehouse in enumerate((self.a, self.b), 1)]
        stations = dict(zip(docs.STATIONS, docs.ROLES, strict=True))
        routing = dict(zip(docs.STEPS, zip(docs.ROLES, (75, 90), strict=True), strict=True))
        docs.seed_schedule(self.aps, project, docs.PLANT, stations, routing, dict.fromkeys(self.orders, 1),
                           self.anchor + timedelta(hours=8))
        config["runtime"].update(plant_namespace=docs.PLANT, planning_model="discrete_job_shop",
                                 execution_source="job_card", shift_start="00:00",
                                 shift_started_at=self.anchor.isoformat(), timezone="UTC")
        config["erpnext"]["timezone"] = "UTC"
        config["resource_aliases"] = {docs.PLANT + ":" + station: station for station in stations}
        config["inventory"] = dict(source_warehouses=[self.a, self.b], wip_warehouse=self.wip)
        self.driver = native.NativeStackE2E()
        self.driver.config_override = replace(load_config(self.config_path), plant_namespace=docs.PLANT,
                                              raw_config=config, planning_model="discrete_job_shop",
                                              timezone="UTC", shift_start="00:00")
        self.addCleanup(self.driver.doCleanups)
        self.driver.setUp()
        self.tool = self.driver._tool
        self.snapshot = self.driver.runtime.sync_snapshot
        self.operator = self.erp_user("Manufacturing User")

    def _transfer(self, order, source):
        entry = self.erp.request("POST", MAKE_TRANSFER, body={
            "work_order_id": order, "purpose": TRANSFER, "qty": 1,
        })["message"]
        entry[docs.KEY] = docs.PLANT
        transfer = docs._submit(self.erp, "Stock Entry", entry)
        item, = transfer["items"]
        self.assertEqual((item["s_warehouse"], item["t_warehouse"], item["qty"]), (source, self.wip, 1))
        row, = self.erp.document("GET", "Work Order", order)["required_items"]
        self.assertEqual((row["source_warehouse"], row["transferred_qty"]), (source, 1))

    def _assert_shortage(self, warehouse):
        shortage, = self.tool("iuos_diagnose")["material_shortages"]
        self.assertEqual((shortage["item"], shortage["warehouse"], shortage["shortage_qty"]),
                         (docs.RAW, warehouse, 1))
        self.assertFalse(self.tool("iuos_plan_schedule")["feasible"])

    def _stock(self, warehouse):
        row, = self.erp.list("Bin", ["actual_qty"], [("item_code", "=", docs.RAW), ("warehouse", "=", warehouse)])
        return row["actual_qty"]

    def test_sources_and_shared_wip(self):
        docs.issue(self.erp, self.data, 2)
        wip_data = _source(self.data, self.wip)
        wip_data["po"] = docs._purchase(self.erp, wip_data, self.anchor)
        self.assertEqual((self._stock(self.a), self._stock(self.b)), (0, 10))
        self._assert_shortage(self.a)
        print("A requires one, A on hand zero, B on hand ten, missing one in A")
        docs._submit(self.erp, "Stock Entry", {
            docs.KEY: docs.PLANT, "company": docs.COMPANY, "stock_entry_type": "Material Receipt",
            "purpose": "Material Receipt", "items": [dict(item_code=docs.RAW, qty=2, t_warehouse=self.a, basic_rate=1)],
        })
        initial, _ = self.dispatch()
        for order, warehouse in zip(self.orders, (self.a, self.b), strict=True):
            self._transfer(order, warehouse)
        docs.issue(self.erp, wip_data)
        self.assertEqual([self._stock(wh) for wh in (self.a, self.b, self.wip)], [1, 9, 1])
        self._assert_shortage(self.wip)
        materials = self.snapshot().planning.time_phased_materials
        self.assertCountEqual([(r.order_id, r.warehouse, r.quantity) for r in materials.requirements],
                              [(order, self.wip, 1) for order in self.orders])
        future, = [r for r in materials.supplies if r.source_doc == wip_data["po"]]
        self.assertEqual((future.warehouse, future.quantity), (self.wip, 2))
        self.assertGreater(future.available_s, 0)
        print("Two transfers to shared WIP, one loss, shortage one despite spare source stock")
        cards = {r.order_id: r.execution_id for r in initial.executions.values() if r.operation_id == docs.STEPS[0]}
        first, second = (cards[order] for order in self.orders)
        release = max(datetime.fromisoformat(r.ends_at) for r in initial.executions.values())
        start = (release - self.anchor) // timedelta(seconds=1) + 10
        self.assertEqual(self.report(first, "start", start), 200)
        self.assertEqual(self.report(first, "complete", start + 75, 1), 200)
        # The first card has released the workstation. Its unconsumed WIP is
        # still claimed even though the second card has a different source.
        self.assertEqual(self.report(second, "start", start + 76), 409)
        scoped, = self.tool("iuos_diagnose", order_ids=[self.orders[1]])["material_shortages"]
        self.assertEqual((scoped["warehouse"], scoped["shortage_qty"]), (self.wip, 1))
        print("Scoped replan also respects the first order's outstanding WIP claim")
        docs.receipt(self.erp, wip_data)
        self.assertEqual(self._stock(self.wip), 3)
        updated = self.snapshot().planning.time_phased_materials
        self.assertFalse(any(r.source_doc == wip_data["po"] for r in updated.supplies))
        self.assertEqual(sum(r.quantity for r in updated.supplies if r.warehouse == self.wip and not r.available_s), 3)
        self.assertFalse(self.tool("iuos_diagnose")["material_shortages"])
        self.assertEqual(self.report(second, "start", start + 77), 200)
        print("Second source rejected after workstation release, accepted after WIP receipt of two")
