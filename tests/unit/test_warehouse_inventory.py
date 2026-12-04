"""Source and WIP balances must remain disjoint all the way through certification."""

from dataclasses import replace
from unittest import TestCase

from iuos.adapters.erpnext_inventory import ERPNextInventoryAdapter
from iuos.domain import ExecutionRecord, MaterialDemand, MaterialSupply, TimePhasedMaterials
from iuos.engine import plan_schedule, verify_plan
from iuos.engine.solver import diagnose_material_shortages
from tests.unit.test_erp_inventory import ORIGIN, StockSite
from tests.unit.test_planning_contract import simple


def graph_with(materials):
    graph = simple(due=600)
    return replace(graph, planning=replace(graph.planning, time_phased_materials=materials))


class WarehouseTests(TestCase):
    def setUp(self):
        site = self.site = StockSite()
        site.inventory = ERPNextInventoryAdapter(ORIGIN, source_warehouses=("source", "second"),
                                                wip_warehouse="work", transport=site.http)
        site.bins[0]["actual_qty"] = 0
        site.bins.append(dict(item_code="part", warehouse="second", actual_qty=9))
        site.jobs[1]["required_items"][0]["source_warehouse"] = "second"
        site.po["items"][0]["warehouse"] = "second"

    def test_source_and_receipt_are_not_fungible(self):
        stock, _ = self.site.read()
        self.assertEqual([(r.warehouse, r.quantity) for r in stock.supplies], [("second", 9), ("second", 3)])
        self.assertEqual({(r.order_id, r.warehouse) for r in stock.requirements},
                         {("one", "source"), ("two", "second")})
        self.site.jobs[0]["required_items"] = [
            dict(item_code="part", required_qty=1, operation="first", source_warehouse="source"),
            dict(item_code="part", required_qty=1, operation="last", source_warehouse="second")]
        stock, _ = self.site.read(["one"])
        self.assertEqual([(r.operation_id, r.warehouse) for r in stock.requirements],
                         [("first", "source"), ("last", "second")])

    def test_missing_transferred_unit_cannot_fall_back_to_raw_stock(self):
        self.site.bins[0]["actual_qty"] = 50
        for job in self.site.jobs:
            job["required_items"][0]["transferred_qty"] = 1
        self.site.bins[1]["actual_qty"] = 1
        stock, _ = self.site.read()
        self.assertEqual(sum(r.quantity for r in stock.requirements if r.warehouse == "work"), 2)
        self.assertEqual(sum(r.quantity for r in stock.supplies if r.warehouse == "work"), 1)
        self.assertEqual(sum(r.quantity for r in stock.requirements if r.warehouse != "work"), 2)

    def test_scoped_plan_respects_another_orders_outstanding_wip_claim(self):
        for job in self.site.jobs:
            job["required_items"][0].update(transferred_qty=1, operation="first")
        self.site.bins[1]["actual_qty"] = 1
        prior = {"card": ExecutionRecord("card", "one", "first", "completed", 1)}
        full, _ = self.site.read(["two"])
        scoped, token = self.site.read(["two"], prior)
        self.assertEqual(sum(r.quantity for r in full.supplies if r.warehouse == "work"), 1)
        self.assertFalse(any(r.warehouse == "work" for r in scoped.supplies))
        self.assertEqual({r.order_id for r in scoped.requirements}, {"two"})
        self.site.jobs[0]["required_items"][0]["consumed_qty"] = 1
        self.assertNotEqual(self.site.read(["two"], prior)[1], token)

    def test_direct_wip_receipt_remains_in_same_account(self):
        line = self.site.po["items"][0]
        line.update(warehouse="work")
        before, token = self.site.read()
        line["received_qty"] = 4
        self.site.bins[1]["actual_qty"] = 3
        after, changed = self.site.read()
        self.assertNotEqual(changed, token)
        for stock, seconds in ((before, 57600), (after, 0)):
            receipt, = [r for r in stock.supplies if r.warehouse == "work"]
            self.assertEqual((receipt.quantity, receipt.available_s), (3, seconds))
            self.assertFalse(any(r.warehouse == "work" for r in stock.requirements))

    def test_solver_diagnosis_and_independent_verification_use_the_same_warehouse(self):
        demand = MaterialDemand("J", "cure", "part", 1, warehouse="A")
        local = MaterialSupply("opening", "part", 0, 1, warehouse="A")
        foreign = replace(local, id="other", warehouse="B", quantity=10)
        good = graph_with(TimePhasedMaterials((demand,), (local, foreign)))
        plan = plan_schedule(good)
        self.assertTrue(plan.feasible)
        proof = verify_plan(plan, good)
        self.assertTrue(proof.verified)
        self.assertEqual({(v["warehouse"], v["closing_balance"]) for v in proof.materials.values()},
                         {("A", 0), ("B", 10)})
        bad = graph_with(TimePhasedMaterials((demand,), (foreign,)))
        shortage, = diagnose_material_shortages(bad)
        self.assertEqual((shortage["warehouse"], shortage["shortage_qty"]), ("A", 1))
        self.assertFalse(plan_schedule(bad).feasible)
        self.assertFalse(verify_plan(plan, bad).verified)
        future = replace(local, id="po", available_s=270)
        rescheduled = plan_schedule(graph_with(TimePhasedMaterials((demand,), (future, foreign))))
        self.assertTrue(rescheduled.feasible)
        self.assertGreaterEqual(rescheduled.operations[0].start_s, 270)
