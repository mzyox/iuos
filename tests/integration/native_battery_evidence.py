"""Shared native read-backs for the battery process acceptance test."""

from datetime import datetime, timedelta
from hashlib import sha256
from statistics import median
from time import perf_counter

from iuos.adapters._openplc_program import program_version
from iuos.engine.st_codegen import prove_st_interlocks, split_plc_programs

SORT, BMS, POT, EOL = "B5-CELL-SORT", "B5-BMS-PREP", "B5-POTTING", "B5-HV-EOL"
KITS, RESIN = "B5-CELL-KIT", "B5-EPOXY-RESIN"
PRIMARY, BACKUP = "B5-POT1", "B5-POT2"
RESOURCES = {"B5-SORT1", "B5-BMS1", PRIMARY, BACKUP, "B5-EOL1"}
COVERAGE = {"operation_dag", "precedence", "min_lag", "time_phased_material", "unavailable_windows"}


def by_operation(records):
    return {(row["order_id"], row["operation_id"]): row for row in records}


class BatteryEvidence:
    def snapshot(self):
        return self.tool("iuos_snapshot")

    def catalog_and_health(self):
        get = self.driver._request
        catalog = get("GET", "/api/v1/catalog")[1]
        self.assertEqual(catalog["plant_namespace"], self.seed.PLANT)
        endpoints = {row["code"]: row["endpoint"] for row in catalog["adapters"]}
        self.assertEqual(set(endpoints), {"ERP", "CAPP", "APS", "MES", "SCADA", "PLC"})
        for key, port in (("ERP", 38080), ("CAPP", 38080), ("MES", 38080), ("APS", 38085), ("SCADA", 38881)):
            self.assertEqual(endpoints[key], f"http://127.0.0.1:{port}")
        for address in ("https://127.0.0.1:38443", "modbus://127.0.0.1:31502"):
            self.assertIn(address, endpoints["PLC"])
        self.assertIn("process-kitting-scheduling", {row["name"] for row in catalog["skills"]})
        health = get("GET", "/api/health")[1]
        self.assertTrue(health["ok"] and health["ring0_chain_valid"], health)
        self.assertEqual(set(health["adapters"]), {"order", "process", "schedule", "execution",
                                                  "inventory", "telemetry", "control"})
        self.assertTrue(all(row["ready"] for row in health["adapters"].values()), health)
        samples = []
        for _ in range(3):
            started = perf_counter()
            state = get("GET", "/api/v1/state")[1]
            samples.append(perf_counter() - started)
            self.assertFalse(state["snapshot_cached"])
            self.assertEqual(set(state["resources"]), RESOURCES)
        print(f"Battery /api/v1/state seconds {samples}, median {median(samples):.3f}", flush=True)
        self.state_median_s = median(samples)
        return state

    def verify(self, plan, *, standby=None):
        self.assertEqual(plan["status"], "OPTIMAL", plan.get("infeasibility_explanation"))
        # Verify against the full shared project, including the idle backup's maintenance calendar.
        proof = self.tool("iuos_verify_plan", plan_id=plan["plan_id"], include_plc_codegen=True)
        self.assertEqual((proof["verified"], proof["smt_status"]), (True, "UNSAT"), proof.get("counterexample"))
        self.assertTrue(COVERAGE <= set(proof["covered_constraints"]), proof["covered_constraints"])
        if standby is None:
            return proof
        self.assertTrue(proof["st_interlocks_proved"])
        self.assertEqual(set(proof["standby_resources"]), {standby})
        self.assertIn("standby_stopped", proof["checked_invariants"])
        programs = dict(split_plc_programs(proof["structured_text"], sorted(RESOURCES)))
        for rid, source in programs.items():
            self.assertEqual(prove_st_interlocks(source, require_stopped=rid == standby), (True, None))
        self.assertNotIn("StartCycle := TRUE", programs[standby])
        self.assertIn("StartCycle := FALSE", programs[standby])
        pot = BACKUP if standby == PRIMARY else PRIMARY
        self.assertRegex(programs[pot], r"_dispense_bar\s*:\s*LREAL\s*:=\s*4\.5;")
        self.assertRegex(programs["B5-EOL1"], r"_cure_temp_c\s*:\s*LREAL\s*:=\s*65\.0;")
        return proof

    def commit(self, plan, proof, before):
        staged = self.tool("iuos_stage_dispatch", plan_id=plan["plan_id"], cert_id=proof["cert_id"])
        self.assertEqual(staged["status"], "pending")
        ticket = staged["approval_id"]
        self.driver._decide(ticket, authenticated=False)
        self.assertEqual(self.tool("iuos_approval_status", approval_id=ticket)["status"], "pending")
        result = self.driver._decide(ticket)
        self.assertEqual(result["status"], "committed", result["decision_note"])
        receipt = {row["adapter"]: row for row in result["receipts"]}
        self.assertEqual(list(receipt), ["schedule", "execution", "control"])
        for record in receipt.values():
            self.assertTrue(record["before_versions"] and record["after_versions"])
        client = self.driver.adapters.control._program
        headers = client.authenticate()
        source, package = client.snapshot(headers)
        self.assertEqual(client.status(headers), "RUNNING")
        self.assertEqual(source, proof["structured_text"])
        self.assertEqual(sha256(source.encode()).hexdigest(), proof["st_sha256"])
        self.assertEqual(receipt["control"]["after_versions"], dict.fromkeys(RESOURCES, program_version(source, package)))
        after = self.snapshot()
        rows = by_operation(after["executions"].values())
        allocations = by_operation(after["schedules"].values())
        previous = by_operation(before["executions"].values())
        prior_aps = by_operation(before["schedules"].values())
        expected = by_operation(plan["operations"])
        self.assertEqual((len(expected), set(rows), set(allocations)), (8, set(expected), set(expected)))
        for key, op in expected.items():
            if previous[key]["state"] in ("completed", "running"):
                self.assertEqual(rows[key], previous[key])
                self.assertEqual(allocations[key], prior_aps[key])
                continue
            position = (op["resource_ids"], op["starts_at"], op["ends_at"])
            job, booking = rows[key], allocations[key]
            self.assertEqual(([job["resource_id"]], job["starts_at"], job["ends_at"]), position)
            self.assertEqual((booking["resource_ids"], booking["starts_at"], booking["ends_at"]), position)
        for row in after["control"].values():
            self.assertTrue(row["registers"])
            self.assertEqual(len(row["registers"]), 20)
            self.assertEqual(row["program_version"], program_version(source, package))
        print(f"Battery {result['tx_id']} committed and read back eight operations and five PLC blocks", flush=True)
        return after

    def dag(self, plan):
        rows = by_operation(plan["operations"])
        self.assertEqual(set(rows), {(order, op) for order in self.orders for op in (SORT, BMS, POT, EOL)})
        for order in self.orders:
            last_branch = max(rows[order, key]["end_s"] for key in (SORT, BMS))
            self.assertGreaterEqual(rows[order, POT]["start_s"], last_branch)
            self.assertGreaterEqual(rows[order, EOL]["start_s"], rows[order, POT]["end_s"] + 900)
        return rows

    def progress(self, snapshot):
        rows = by_operation(snapshot["executions"].values())
        cards = {k: self.erp.document("GET", "Job Card", r["execution_id"]) for k, r in rows.items()}
        # ERPNext includes other cards' scheduled logs when checking overlaps.
        start = max(datetime.fromisoformat(row["ends_at"]) for row in rows.values()) + timedelta(seconds=10)
        first, second = self.orders

        def report(order, op, action, offset):
            return self.event(cards[order, op], action, (start + timedelta(seconds=offset)).isoformat())

        def accept(event):
            saved = self.send(event)
            self.assertEqual(self.send(event), saved)
            return saved

        receipts = [accept(report(first, SORT, "start", 0)), accept(report(first, BMS, "start", 2)),
                    accept(report(first, SORT, "complete", 60))]
        deferred = report(first, POT, "start", 80)
        self.refused(deferred, status=409)
        self.assertEqual(self.ledger(), {row["event_id"]: row for row in receipts})
        receipts += [accept(report(first, BMS, "complete", 73)), accept(deferred),
                     accept(report(first, POT, "complete", 155)), accept(report(second, BMS, "start", 161))]
        self.assertEqual(self.ledger(), {row["event_id"]: row for row in receipts})
        live = self.snapshot()
        actual = by_operation(live["executions"].values())
        self.assertCountEqual([r["state"] for r in actual.values()], ["completed"] * 3 + ["running"] + ["scheduled"] * 4)
        for row in receipts:
            job = actual[row["order_id"], row["operation_id"]]
            field = "actual_starts_at" if row["action"] == "start" else "actual_ends_at"
            self.assertEqual(job[field], row["occurred_at"])
            self.assertEqual(job["resource_id"], rows[row["order_id"], row["operation_id"]]["resource_id"])
            if row["action"] == "complete":
                self.assertEqual(job["completed_quantity"], 1)
        return live, (start + timedelta(seconds=169)).isoformat()
