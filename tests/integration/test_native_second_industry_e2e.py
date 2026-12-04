"""Exercise the battery work orders on the dedicated ERPNext, frePPLe, FUXA and OpenPLC stack."""

from datetime import UTC, datetime, timedelta
import os
from unittest import TestCase, skipUnless

from iuos.app.config import load_config
from tests.integration import test_native_stack_e2e as native
from tests.integration.native_battery_evidence import (
    BACKUP, BMS, COVERAGE, EOL, KITS, POT, PRIMARY, RESIN, SORT, BatteryEvidence, by_operation,
)
from tests.integration import test_native_rolling_shift as rolling
from tests.integration.test_native_station_event import Reports


@skipUnless(os.environ.get("IUOS_RUN_SECOND_INDUSTRY_E2E") == "1", "requires iuos-auto-validation")
class SecondIndustryAcceptance(Reports, BatteryEvidence, TestCase):
    def setUp(self):
        from deploy.bootstrap import seed_battery_ot
        self.seed = seed_battery_ot
        self.config_path = self.seed.PROFILE
        # Job Card actuals must be in the past even during the first hour of the UTC day.
        now = datetime.now(UTC)
        anchor = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if now - anchor < timedelta(hours=1):
            anchor -= timedelta(days=1)
        self.addCleanup(self.seed.reset)
        self.data = self.seed.prepare(anchor=anchor)
        self.erp, _ = self.seed.clients()
        self.orders = self.data["orders"]
        self.driver = native.NativeStackE2E()
        self.driver.config_override = load_config(self.config_path)
        self.assertEqual(self.driver.config_override.plant_namespace, "plant.default.battery")
        self.addCleanup(self.driver.doCleanups)
        self.driver.setUp()
        self.tool = self.driver._tool
        self.operator = rolling.NativeRollingShiftTests.erp_user(self, "Manufacturing User")
        self.track_events()

    def route(self, state):
        self.assertEqual(set(state["orders"]), set(self.orders))
        aliases = [self.erp.document("GET", "Work Order", oid)["custom_iuos_external_id"] for oid in self.orders]
        self.assertEqual(aliases, ["B5-WO-1", "B5-WO-2"])
        bom = self.erp.document("GET", "BOM", self.data["bom"])
        self.assertEqual((bom["item"], bom["docstatus"], bom["with_operations"]), ("B5-MODULE-PACK", 1, 1))
        self.assertEqual({r["operation"]: r["sequence_id"] for r in bom["operations"]}, {SORT: 10, BMS: 10, POT: 20, EOL: 30})
        process = state["processes"][self.data["bom"]]
        ops = {r["operation_id"]: r for r in process["operations"]}
        self.assertCountEqual(ops[POT]["predecessor_ids"], [SORT, BMS])
        self.assertEqual((ops[EOL]["predecessor_ids"], ops[EOL]["min_lag_s"]), ([POT], 900))
        resources = state["resources"]
        for key, skill in ((SORT, "ir_grading"), (BMS, "firmware_flash"), (POT, "vacuum_dispense"), (EOL, "hipot_test")):
            self.assertEqual(ops[key]["required_capabilities"], [skill])
        self.assertEqual(resources[PRIMARY]["capabilities"], resources[BACKUP]["capabilities"])
        self.assertIn("vacuum_dispense", resources[PRIMARY]["capabilities"])
        self.assertLess(resources[PRIMARY]["metrics"]["power_kw"], resources[BACKUP]["metrics"]["power_kw"])
        self.assertTrue(resources[BACKUP]["unavailable_windows"])

    def shortage(self, state):
        materials = state["planning"]["materials"]
        self.assertCountEqual([(r["order_id"], r["operation_id"], r["item"], r["quantity"])
                               for r in materials["requirements"]],
                              [(o, op, item, 1) for o in self.orders for op, item in ((SORT, KITS), (POT, RESIN))])
        resin = [r for r in materials["supplies"] if r["item"] == RESIN]
        opening, arrival = sorted(resin, key=lambda r: r["available_s"])
        self.assertEqual((opening["available_s"], opening["quantity"], arrival["quantity"]), (0, 1, 2))
        self.assertEqual(arrival["source_doc"], self.data["po"])
        self.assertGreater(arrival["available_s"], max(row["due_s"] for row in state["orders"].values()))
        warehouse = self.data["warehouses"]
        bins = list(self.erp.list("Bin", ["warehouse", "actual_qty", "reserved_qty_for_production"],
                                  [("item_code", "=", RESIN), ("warehouse", "in", [warehouse["raw"], warehouse["quarantine"]])]))
        stocks = {r["warehouse"]: r for r in bins}
        self.assertEqual(stocks[warehouse["quarantine"]]["actual_qty"], 10)
        self.assertEqual((stocks[warehouse["raw"]]["actual_qty"], stocks[warehouse["raw"]]["reserved_qty_for_production"]),
                         (2, 3))
        external = self.erp.document("GET", "Work Order", self.data["external"])
        self.assertEqual((external["docstatus"], external["custom_iuos_plant_namespace"]),
                         (1, self.seed.PLANT + ".external"))
        options = {"horizon_s": arrival["available_s"] + 3600}
        hard = self.tool("iuos_plan_schedule", diagnose_thresholds=True, **options)
        self.assertEqual((hard["status"], hard["feasible"]), ("INFEASIBLE", False))
        shortage, = hard["material_shortages"]
        self.assertEqual((shortage["item"], shortage["available_qty"], shortage["required_qty"], shortage["shortage_qty"]),
                         (RESIN, 1, 2, 1))
        core = hard["infeasibility_explanation"]["sufficient_conflict_set"]
        self.assertTrue(any(r["constraint"] == "time_phased_material" and r.get("item") == RESIN for r in core), core)
        self.assertTrue(any(r["constraint"] == "hard_deadline" and r["object_id"] in self.orders for r in core), core)
        thresholds = hard["critical_thresholds"]
        self.assertCountEqual([r["order_id"] for r in thresholds], self.orders)
        # Only one order can use the initial resin. The other needs receipt + pot + cure + EOL.
        earliest = arrival["available_s"] + 75 + 900 + 60
        for row in thresholds:
            self.assertEqual((row["status"], row["earliest_feasible_due_s"]), ("exact", earliest))
            self.assertLess(row["original_due_s"], earliest)
        self.soft_probe(options, state, earliest)

    def soft_probe(self, options, state, earliest):
        soft = self.tool("iuos_plan_schedule", allow_tardiness=True, **options)
        proof = self.verify(soft)
        self.assertIn("tardiness", proof["checked_invariants"])
        ops = self.dag(soft)
        expected = {}
        best = []
        for order, spec in state["orders"].items():
            expected[order] = max(0, ops[order, EOL]["end_s"] - spec["due_s"])
            best.append((earliest - spec["due_s"]) * spec["tardiness_weight"])
        self.assertEqual(soft["tardiness_s"], expected)
        weighted = sum(s * state["orders"][key]["tardiness_weight"] for key, s in expected.items())
        self.assertEqual((soft["total_tardiness_s"], weighted), (min(best), min(best)))
        self.assertEqual(self.driver._request("GET", "/api/v1/approvals")[1], [])
        self.assertEqual(self.snapshot()["schedules"], state["schedules"])

    def receive(self):
        receipt = self.erp.document("GET", "Purchase Receipt", self.seed.receipt(self.erp, self.data))
        line, = receipt["items"]
        self.assertEqual((receipt["docstatus"], line["purchase_order"], line["item_code"], line["warehouse"], line["qty"]),
                         (1, self.data["po"], RESIN, self.data["warehouses"]["raw"], 2))
        snapshot = self.snapshot()
        supplies = snapshot["planning"]["materials"]["supplies"]
        self.assertCountEqual([(r["item"], r["quantity"], r["available_s"]) for r in supplies],
                              [(KITS, 2, 0), (RESIN, 3, 0)])
        return snapshot

    def material_ledger(self, proof, plan):
        ops = by_operation(plan["operations"])
        for item, step, opening in ((KITS, SORT, 2), (RESIN, POT, 3)):
            ledger = proof["materials"][item]
            self.assertEqual((ledger["opening_balance"], ledger["historical_issued"], ledger["pending_demand"],
                              ledger["total_consumed"], ledger["closing_balance"]), (opening, 1, 1, 2, opening - 2))
            issues = [(row["order_id"], row["quantity"], row["execution_state"], row["time_s"])
                      for row in ledger["events"] if row["kind"] == "consumption"]
            self.assertCountEqual(issues, [(order, 1, state, ops[order, step]["start_s"]) for order, state in
                                          zip(self.orders, ("completed", "scheduled"), strict=True)])

    def rolling(self, reported, cutoff):
        first, second = self.orders
        self.seed.set_hot(PRIMARY, temperature=self.driver.config_override.max_spindle_temp_c + 10)
        hot = self.tool("iuos_diagnose")["allocation_faults"]
        self.assertTrue(any(r["resource_id"] == PRIMARY and r["order_id"] == second and r["operation_id"] == POT and
                            r["overheated"] and not r["stale"] for r in hot), hot)
        plan = self.tool("iuos_plan_schedule", as_of=cutoff)
        self.assertEqual(plan["status"], "OPTIMAL", plan.get("infeasibility_explanation"))
        ops = self.dag(plan)
        previous = by_operation(reported["executions"].values())
        self.assertEqual((ops[first, POT]["resource_ids"], ops[second, POT]["resource_ids"]), ([PRIMARY], [BACKUP]))
        for key, op in ops.items():
            job = previous[key]
            if job["state"] == "scheduled":
                self.assertGreaterEqual(op["starts_at"], cutoff)
                continue
            self.assertEqual((op["starts_at"], op["resource_ids"]), (job["actual_starts_at"], [job["resource_id"]]))
            if job["state"] == "completed":
                self.assertEqual(op["ends_at"], job["actual_ends_at"])
            else:
                self.assertEqual(key, (second, BMS))
                self.assertGreater(op["ends_at"], cutoff)
        self.assertGreaterEqual(datetime.fromisoformat(ops[first, EOL]["starts_at"]),
                                datetime.fromisoformat(previous[first, POT]["actual_ends_at"]) + timedelta(seconds=900))
        proof = self.verify(plan, standby=PRIMARY)
        self.assertEqual((plan["as_of"], proof["as_of"]), (cutoff, cutoff))
        self.material_ledger(proof, plan)
        self.commit(plan, proof, reported)
        self.assertIs(self.tool("iuos_audit_trace", limit=100)["chain_valid"], True)

    def test_battery_process_closed_loop(self):
        state = self.catalog_and_health()
        self.route(state)
        self.shortage(state)
        received = self.receive()
        plan = self.tool("iuos_plan_schedule")
        self.assertTrue(COVERAGE <= set(plan["covered_constraints"]))
        ops = self.dag(plan)
        for order in self.orders:
            self.assertEqual(ops[order, POT]["resource_ids"], [PRIMARY])
        proof = self.verify(plan, standby=BACKUP)
        initial = self.commit(plan, proof, received)
        reported, cutoff = self.progress(initial)
        self.rolling(reported, cutoff)
        self.assertLess(self.state_median_s, 2.0)
