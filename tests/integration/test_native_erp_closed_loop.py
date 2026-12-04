"""Real submitted ERP transactions and Job Cards in a separate plant on the validation stack."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
from threading import Barrier
from unittest import TestCase, skipUnless

from deploy.bootstrap.seed_config import load_seed_config
from deploy.bootstrap import seed_discrete as documents
from iuos.adapters.http_client import AdapterError
from iuos.adapters.shift_erp import erp_client
from iuos.app.config import load_config
from tests.integration import test_native_stack_e2e as native
from tests.integration import test_native_rolling_shift as rolling

ROOT = Path(__file__).resolve().parents[2]
PLANT = documents.PLANT
REPORT = "/api/method/iuos_mes.job_card.transition"


@skipUnless(os.environ.get("IUOS_RUN_ERP_CLOSED_LOOP") == "1", "requires validation Docker project")
class NativeClosedLoop(TestCase):
    erp_user = rolling.NativeRollingShiftTests.erp_user

    def setUp(self):
        self.config_path = Path(os.environ.get("IUOS_NATIVE_INTEGRATION_CONFIG", ROOT / "iuos.toml"))
        config, credentials = load_seed_config(self.config_path)
        project = config["runtime"]["compose_project"]
        self.assertEqual(project, "iuos-auto-validation")
        self.erp = erp_client(config["erpnext"], credentials["erpnext"])
        self.anchor = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        self.aps = credentials["frepple"]
        self.addCleanup(self.reset)
        self.data = documents.seed_plant(self.erp, self.aps, project, self.anchor)
        self.first, self.second = self.data["operations"]
        self.orders = self.data["orders"]
        config["runtime"].update(plant_namespace=PLANT, planning_model="discrete_job_shop", execution_source="job_card",
                                 shift_start="00:00", shift_started_at=self.anchor.isoformat(), timezone="UTC")
        config["erpnext"]["timezone"] = "UTC"
        config["resource_aliases"] = {PLANT + ":" + name: name for name in self.data["resources"]}
        warehouses = self.data["warehouses"]
        config["inventory"] = dict(source_warehouses=[warehouses["raw"]], wip_warehouse=warehouses["wip"])
        self.driver = native.NativeStackE2E()
        self.driver.config_override = replace(load_config(self.config_path), plant_namespace=PLANT, raw_config=config,
                                              planning_model="discrete_job_shop", timezone="UTC", shift_start="00:00")
        self.addCleanup(self.driver.doCleanups)
        self.driver.setUp()
        self.tool = self.driver._tool
        self.snapshot = self.driver.runtime.sync_snapshot
        self.operator = self.erp_user("Manufacturing User")
        self.viewer = self.erp_user()

    def reset(self):
        documents.reset_plant(self.erp, self.aps)
        self.assertFalse(list(self.erp.list("Work Order", ["name"], [("custom_iuos_plant_namespace", "=", PLANT),
                                                               ("docstatus", "!=", 2)])))
        print("E  ERPNext and frePPLe plant transactions reset")

    def stamp(self, seconds):
        return (self.anchor + timedelta(seconds=seconds)).isoformat()

    def report(self, name, action, second, qty=None, client=None, gate=None):
        before = self.erp.document("GET", "Job Card", name)
        body = dict(name=name, modified=before["modified"], action=action, occurred_at=self.stamp(second))
        if qty is not None:
            body["completed_quantity"] = qty
        if gate:
            gate.wait(15)
        try:
            (client or self.operator).request("POST", REPORT, body=body)
        except AdapterError as exc:
            if exc.status not in (403, 409):
                raise
            self.assertEqual(self.erp.document("GET", "Job Card", name), before)
            return exc.status
        return 200

    def prove(self, second=None):
        plan = self.tool("iuos_plan_schedule", **({"as_of": self.stamp(second)} if second is not None else {}))
        self.assertTrue(plan["feasible"], plan.get("infeasibility_explanation"))
        self.assertEqual(len(plan["operations"]), 4)
        proof = self.tool("iuos_verify_plan", plan_id=plan["plan_id"])
        self.assertTrue(proof["verified"], proof.get("counterexample"))
        self.assertEqual(proof["smt_status"], "UNSAT")
        ticket = self.tool("iuos_stage_dispatch", plan_id=plan["plan_id"], cert_id=proof["cert_id"])
        return plan, proof, ticket["approval_id"]

    def dispatch(self, second=None):
        plan, proof, ticket = self.prove(second)
        result = self.driver._decide(ticket)
        self.assertEqual(result["status"], "committed", result["decision_note"])
        graph = self.snapshot()
        self.assertEqual((len(graph.schedules), len(graph.executions)), (4, 4))
        expected = {(row["order_id"], row["operation_id"]): row for row in plan["operations"]}
        for card in graph.executions.values():
            if card.assignment_locked():
                continue
            op = expected[card.order_id, card.operation_id]
            self.assertEqual((card.resource_id, card.starts_at, card.ends_at),
                             (op["resource_ids"][0], op["starts_at"], op["ends_at"]))
            self.assertTrue(card.process_version)
        self.assertFalse(self.tool("iuos_diagnose")["process_version_drift"])
        print(f"Z3 UNSAT, Ring-0 {ticket} committed, four APS allocations and Job Cards verified")
        return graph, proof

    def shortage(self):
        graph = self.snapshot()
        self.assertCountEqual(graph.orders, self.orders)
        self.assertEqual(len(graph.executions), 4)
        self.assertEqual({op.processing_s for p in graph.processes.values() for op in p.operations}, {75, 90})
        materials = graph.planning.time_phased_materials
        self.assertEqual(sum(row.quantity for row in materials.requirements), 2)
        self.assertEqual(sum(row.quantity for row in materials.supplies if not row.available_s), 1)
        future, = [row for row in materials.supplies if row.available_s > 0]
        self.assertEqual(future.quantity, 2)
        self.assertEqual(self.erp.document("GET", "Purchase Order", future.source_doc)["docstatus"], 1)
        diagnosis = self.tool("iuos_diagnose")
        self.assertFalse(diagnosis["capability_gaps"], diagnosis)
        shortage, = diagnosis["material_shortages"]
        self.assertEqual((shortage["available_qty"], shortage["shortage_qty"]), (1, 1))
        plan = self.tool("iuos_plan_schedule")
        self.assertFalse(plan["feasible"])
        self.assertTrue(plan["infeasibility_explanation"]["sufficient_conflict_set"])
        print(f"A  net 1, required 2, missing 1, late {future.source_doc} qty 2, conflict confirmed")
        documents.receipt(self.erp, self.data)
        updated = self.snapshot()
        self.assertNotEqual(graph.version_tokens["inventory:stock"], updated.version_tokens["inventory:stock"])
        supplies = updated.planning.time_phased_materials.supplies
        self.assertEqual(sum(row.quantity for row in supplies), 3)
        self.assertTrue(all(row.available_s == 0 for row in supplies))
        print("B  submitted purchase receipt, opening 3, outstanding 0")

    def progress(self, graph):
        cards = {(r.order_id, r.operation_id): r.execution_id for r in graph.executions.values()}
        contenders = [cards[order, self.first] for order in self.orders]
        # ERPNext also checks overlap against *scheduled* logs. Simulate a late
        # shift after both windows so either contender can legitimately win.
        release = max(datetime.fromisoformat(row.ends_at) for row in graph.executions.values())
        start = (release - self.anchor) // timedelta(seconds=1) + 10
        self.cutoff = start + 110
        print(f"C  last planned end {release.isoformat()}, both contenders start at {self.stamp(start)}")
        self.assertEqual(self.report(contenders[0], "start", start, client=self.viewer), 403)
        self.assertEqual(self.report(cards[self.orders[0], self.second], "start", start), 409)
        blocked = cards[self.orders[0], self.second]
        prior = self.erp.document("GET", "Job Card", blocked)
        with self.assertRaises(AdapterError) as caught:
            self.operator.document("PUT", "Job Card", blocked, {
                "modified": prior["modified"],
                "time_logs": [{"from_time": self.stamp(start)[:19].replace("T", " ")}],
            })
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.erp.document("GET", "Job Card", blocked), prior)
        gate = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda key: self.report(key, "start", start, gate=gate), contenders))
        self.assertCountEqual(results, [200, 409])
        print(f"C  same workstation results {results}")
        winner = self.orders[results.index(200)]
        card = cards[winner, self.first]
        self.assertEqual(self.report(card, "complete", start - 5, 1), 409)
        self.assertEqual(self.report(card, "complete", start + 75, 2), 409)
        self.assertEqual(self.report(card, "complete", start + 75, 1), 200)
        self.assertEqual(self.report(card, "start", start + 76), 409)
        self.assertEqual(self.report(cards[winner, self.second], "start", start + 80), 200)
        rows = self.snapshot().executions
        self.assertCountEqual([r.state for r in rows.values()], ["running", "completed", "scheduled", "scheduled"])
        print("C  ERPNext rejected unauthorized, premature, concurrent, reversed, excessive and repeated reports")
        self.assertEqual((rows[card].actual_starts_at, rows[card].actual_ends_at, rows[card].completed_quantity),
                         (self.stamp(start), self.stamp(start + 75), 1))
        self.assertEqual(rows[cards[winner, self.second]].actual_starts_at, self.stamp(start + 80))
        return {key: row for key, row in rows.items() if row.assignment_locked()}

    def test_native_erp_closed_loop(self):
        self.shortage()
        initial, _ = self.dispatch()
        locked = self.progress(initial)
        documents.issue(self.erp, self.data, 1)
        updated, proof = self.dispatch(self.cutoff)
        self.assertEqual({key: updated.executions[key] for key in locked}, locked)
        pending = [row for key, row in updated.executions.items() if key not in locked]
        self.assertTrue(all(row.starts_at >= self.stamp(self.cutoff) for row in pending))
        self.assertTrue(any(row.starts_at != initial.executions[row.execution_id].starts_at for row in pending))
        ledger, = proof["materials"].values()
        self.assertEqual((ledger["opening_balance"], ledger["historical_issued"], ledger["pending_demand"],
                          ledger["closing_balance"]), (2, 1, 1, 0))
        print("C  actuals preserved, stock 2, historical issue 1, pending 1, closing 0")
        _, _, ticket = self.prove(self.cutoff + 30)
        before = self.snapshot()
        documents.issue(self.erp, self.data, 1)
        decision = self.driver._decide(ticket)
        self.assertEqual(decision["status"], "rolled_back", decision["decision_note"])
        self.assertIn("inventory:stock", decision["decision_note"])
        after = self.snapshot()
        self.assertEqual((after.schedules, after.executions), (before.schedules, before.executions))
        self.assertTrue(self.tool("iuos_diagnose")["material_shortages"])
        unfunded, = [r for r in pending if r.operation_id == self.first]
        self.assertEqual(self.report(unfunded.execution_id, "start", self.cutoff + 40), 409)
        print("D  stock taken during approval, dispatch and unfunded start refused, both systems unchanged")
