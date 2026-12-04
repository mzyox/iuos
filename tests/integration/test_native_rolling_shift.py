"""Exercise native ERP reporting, rolling certification and Ring-0 on the dedicated plant."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import os
from pathlib import Path
import subprocess
import sys
from threading import Barrier
from time import perf_counter
from unittest import TestCase, skipUnless
from uuid import uuid4

from deploy.bootstrap.seed_config import load_seed_config
from iuos.adapters.shift_erp import MATERIAL_SUPPLY, erp_client
from iuos.adapters.erpnext_dispatch import DOCTYPE
from iuos.adapters.http_client import AdapterError
from tests.integration import test_native_stack_e2e as native


ROOT = Path(__file__).resolve().parents[2]
TRANSITION = "/api/method/iuos_mes.api.transition"


@skipUnless(os.environ.get("IUOS_RUN_ROLLING_SHIFT") == "1", "requires the iuos-auto-validation Docker project")
class NativeRollingShiftTests(TestCase):
    def setUp(self):
        self.driver = native.NativeStackE2E()
        self.addCleanup(self.driver.doCleanups)
        self.driver.setUp()
        config = self.driver.runtime.config
        self.assertEqual(config.raw_config["runtime"]["compose_project"], "iuos-auto-validation")
        self.assertEqual(config.planning_model, "automotive-sequence")
        self.scope = [("plant_namespace", "=", config.plant_namespace)]
        self.config_path = Path(os.environ.get("IUOS_NATIVE_INTEGRATION_CONFIG", ROOT / "iuos.toml"))
        config, credentials = load_seed_config(self.config_path)
        self.erp = erp_client(config["erpnext"], credentials["erpnext"])

    def state(self):
        start = perf_counter()
        _, state = self.driver._request("GET", "/api/v1/state")
        elapsed = perf_counter() - start
        self.assertFalse(state["snapshot_cached"])
        print(f"Live /state: {elapsed:.3f}s; APS={len(state['schedules'])}, MES={len(state['executions'])}", flush=True)
        return state, elapsed

    def dispatch(self, as_of=None):
        tool = self.driver._tool
        plan = tool("iuos_plan_schedule", **({"as_of": as_of} if as_of else {}))
        self.assertIn(plan["status"], ("OPTIMAL", "FEASIBLE"), plan)
        proof = tool("iuos_verify_plan", plan_id=plan["plan_id"])
        self.assertEqual((proof["verified"], proof["smt_status"]), (True, "UNSAT"))
        if as_of:
            self.assertEqual((plan["as_of"], proof["as_of"]), (as_of, as_of))
        staged = tool("iuos_stage_dispatch", plan_id=plan["plan_id"], cert_id=proof["cert_id"])
        result = self.driver._decide(staged["approval_id"])
        self.assertEqual(result["status"], "committed", result["decision_note"])
        self.assertEqual(len(staged["operations"]), 48)
        print(f"Ring-0 committed {staged['approval_id']}, 48 operations; Z3 proof {proof['smt_status']}", flush=True)
        return plan, proof

    def rows(self):
        rows = self.erp.list(DOCTYPE, ["name", "operation_id"], self.scope)
        return {row["operation_id"]: row["name"] for row in rows}

    def document(self, op):
        return self.erp.document("GET", DOCTYPE, self.names[op])

    def report(self, op, action, stamp, quantity=None, *, client=None, doc=None):
        doc = doc or self.document(op)
        body = dict(name=doc["name"], modified=doc["modified"], action=action, occurred_at=stamp)
        if quantity is not None:
            body["completed_quantity"] = quantity
        return (client or self.operator).request("POST", TRANSITION, body=body)

    def save(self, op, **fields):
        doc = self.document(op)
        return self.operator.document("PUT", DOCTYPE, doc["name"], {**fields, "modified": doc["modified"]})

    def reject(self, op, description, operation, *, status=409):
        before = self.document(op)
        with self.assertRaises(AdapterError, msg=description) as caught:
            operation()
        self.assertEqual(caught.exception.status, status, description)
        self.assertEqual(self.document(op), before, description)
        print(f"ERPNext refused {description} (HTTP {status}, document unchanged)", flush=True)

    def erp_user(self, role=None):
        email = f"iuos-validation-{uuid4().hex}@example.invalid"
        permissions = ({"user_type": "System User", "roles": [{"role": role}]} if role
                       else {"user_type": "Website User"})
        user = self.erp.request("POST", "/api/resource/User", body={
            "email": email, "first_name": "Shift validation", "send_welcome_email": 0, **permissions,
        })["data"]
        self.addCleanup(self.erp.document, "DELETE", "User", user["name"])
        keys = self.erp.request("POST", "/api/method/frappe.core.doctype.user.user.generate_keys", body={"user": email})
        api_key = self.erp.document("GET", "User", email)["api_key"]
        config, credentials = load_seed_config(self.config_path)
        client = erp_client(config["erpnext"], {**credentials["erpnext"], "api_key": api_key,
                                                "api_secret": keys["message"]["api_secret"]})
        self.assertEqual(client.request("GET", "/api/method/frappe.auth.get_logged_user")["message"], email)
        return client

    def check_permissions(self):
        # Both people have working API tokens. Only the manufacturing operator can report.
        viewer = self.viewer
        op, stamp = "W/V06", self.stamp(0)
        self.reject(op, "report by a user without write permission",
                    lambda: self.report(op, "start", stamp, client=viewer), status=403)
        doc = self.document(op)
        self.reject(op, "ordinary save by a user without write permission",
                    lambda: viewer.document("PUT", DOCTYPE, doc["name"], dict(
                        modified=doc["modified"], state="running", actual_starts_at=stamp)), status=403)

    def stamp(self, seconds):
        return (self.anchor + timedelta(seconds=seconds)).isoformat()

    def report_progress(self):
        self.check_permissions()
        self.reject("P/V06", "unfinished welding predecessor", lambda: self.report("P/V06", "start", self.stamp(60)))
        self.reject("P/V06", "unfinished predecessor via ordinary save",
                    lambda: self.save("P/V06", state="running", actual_starts_at=self.stamp(60)))
        self.reject("W/V06", "timezone-free actual start",
                    lambda: self.report("W/V06", "start", self.stamp(0).split("+")[0]))
        self.report("W/V06", "start", self.stamp(0))
        self.report("P/V02", "start", self.stamp(60))  # V02 entered the shift in the white-body buffer.
        self.report("A/V03", "start", self.stamp(80))  # V03 entered the shift in the painted-body buffer.
        self.reject("W/V06", "duplicate start", lambda: self.report("W/V06", "start", self.stamp(0)))
        self.reject("W/V06", "completion before actual start",
                    lambda: self.report("W/V06", "complete", self.stamp(-1), 1))
        self.reject("W/V06", "non-increasing time via ordinary save",
                    lambda: self.save("W/V06", state="completed", actual_ends_at=self.stamp(0), completed_quantity=1))
        self.reject("W/V06", "more than one unit completed", lambda: self.report("W/V06", "complete", self.stamp(150), 2))
        self.reject("W/V06", "zero completed quantity via ordinary save",
                    lambda: self.save("W/V06", state="completed", actual_ends_at=self.stamp(150), completed_quantity=0))
        self.report("W/V06", "complete", self.stamp(150), 1)
        self.save("P/V02", state="completed", completed_quantity=1, actual_ends_at=self.stamp(195))
        self.report("A/V03", "complete", self.stamp(223), 1)
        self.reject("P/V02", "duplicate completion", lambda: self.report("P/V02", "complete", self.stamp(195), 1))
        self.reject("P/V02", "reopen completed work via ordinary save",
                    lambda: self.save("P/V02", state="running", actual_ends_at="", completed_quantity=0))
        self.report("A/V02", "start", self.stamp(290))
        state, _ = self.state()
        locked = {key: row for key, row in state["executions"].items() if row["state"] != "scheduled"}
        self.assertEqual({row["state"] for row in state["executions"].values()}, {"scheduled", "running", "completed"})
        expected = {"W/V06": (0, 150), "P/V02": (60, 195), "A/V03": (80, 223), "A/V02": (290, None)}
        self.assertEqual({row["operation_id"] for row in locked.values()}, expected.keys())
        for row in locked.values():
            start, end = expected[row["operation_id"]]
            self.assertEqual(datetime.fromisoformat(row["actual_starts_at"]), datetime.fromisoformat(self.stamp(start)))
            self.assertEqual(row["completed_quantity"], int(end is not None))
            if end is None:
                self.assertEqual((row["state"], row["actual_ends_at"]), ("running", ""))
            else:
                self.assertEqual(row["state"], "completed")
                self.assertEqual(datetime.fromisoformat(row["actual_ends_at"]), datetime.fromisoformat(self.stamp(end)))
        return locked

    def delay_receipt(self):
        receipt, = self.erp.list(MATERIAL_SUPPLY, ["name", "modified", "available_time"],
                                 [*self.scope, ("supply_id", "=", "MAT-ASN-01")])
        self.assertEqual(datetime.strptime(receipt["available_time"], "%H:%M:%S").time(), self.anchor.time().replace(minute=10))
        self.erp.document("PUT", MATERIAL_SUPPLY, receipt["name"],
                          {"modified": receipt["modified"], "available_time": "08:41:00"})

    def check_material(self, state, proof):
        materials = state["planning"]["materials"]
        requirement, = materials["requirements"]
        self.assertEqual(requirement, dict(item="PACK-STD", option="battery", stage="A", consume_at="start", quantity=1))
        self.assertCountEqual([(r["id"], r["quantity"], r["available_at"]) for r in materials["supplies"]],
                              [("MAT-OPEN-01", 2, "08:00:00"), ("MAT-ASN-01", 3, "08:41:00")])
        batteries = {v["id"] for v in state["planning"]["units"] if "battery" in v["options"]}
        issued, pending = [], []
        for row in state["executions"].values():
            unit = row["unit_id"]
            if unit not in batteries or row["operation_id"] != f"A/{unit}":
                continue
            history = row["state"] != "scheduled"
            stamp = row["actual_starts_at"] if history else row["starts_at"]
            seconds = (datetime.fromisoformat(stamp) - self.anchor) // timedelta(seconds=1)
            (issued if history else pending).append((unit, seconds, row["state"], requirement["quantity"]))
        self.assertCountEqual(issued, [("V03", 80, "completed", 1), ("V02", 290, "running", 1)])
        self.assertEqual(len(pending), 3)
        self.assertTrue(all(start >= 41 * 60 for _, start, _, _ in pending))
        ledger = proof["materials"]["PACK-STD"]
        self.assertCountEqual([(e["id"], e["time_s"], e["execution_state"], e["quantity"])
                               for e in ledger["events"] if e["kind"] == "consumption"], issued + pending)
        self.assertEqual([ledger[k] for k in ("opening_balance", "historical_issued", "available_for_pending",
                                              "expected_arrivals", "pending_demand", "closing_balance")],
                         [2, 2, 0, 3, 3, 0])
        print(f"PACK-STD opening=2, issues={sorted(issued)}, available at as_of=0, "
              f"08:41 receipt=3, pending issues={sorted(pending)}, final balance=0", flush=True)

    def check_windows(self, plan, locked, updated, as_of):
        by_op = {op["operation_id"]: (op["resource_ids"][0], op) for op in plan["operations"]}
        release = {}
        for record in locked.values():
            op = record["operation_id"]
            line, row = by_op[op]
            self.assertEqual(line, record["resource_id"])
            start = datetime.fromisoformat(record["actual_starts_at"])
            if record["state"] == "running":
                end = start + (datetime.fromisoformat(record["ends_at"]) - datetime.fromisoformat(record["starts_at"]))
            else:
                end = datetime.fromisoformat(record["actual_ends_at"])
            self.assertEqual((row["start_s"], row["end_s"]),
                             tuple((stamp-self.anchor) // timedelta(seconds=1) for stamp in (start, end)))
            release[line] = max(end, release.get(line, end))
        for record in updated["executions"].values():
            if record["state"] == "scheduled":
                earliest = max(as_of, release.get(record["resource_id"], as_of))
                self.assertGreaterEqual(datetime.fromisoformat(record["starts_at"]), earliest, record["operation_id"])
        # Board-to-board transfer of V06 is measured from recorded welding completion.
        self.assertGreaterEqual(by_op["P/V06"][1]["start_s"], by_op["W/V06"][1]["end_s"] + 90)
        self.assertGreaterEqual(by_op["A/V02"][1]["start_s"], by_op["P/V02"][1]["end_s"] + 75)

    def check_concurrent_starts(self, state, line, *, ordinary_save=False):
        # Both contenders are first operations and the line has already been released.
        candidates = [r for r in state["executions"].values() if r["resource_id"] == line and r["state"] == "scheduled"]
        self.assertGreaterEqual(len(candidates), 2)
        contenders = [(r["operation_id"], self.document(r["operation_id"])) for r in candidates[:2]]
        barrier = Barrier(2)

        def start(contender):
            op, doc = contender
            barrier.wait(timeout=10)
            try:
                if not ordinary_save or op == contenders[0][0]:
                    self.report(op, "start", self.stamp(295), doc=doc)
                else:
                    self.operator.document("PUT", DOCTYPE, doc["name"],
                                           dict(modified=doc["modified"], state="running", actual_starts_at=self.stamp(295)))
            except AdapterError as exc:
                return exc.status
            return 200

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(start, contenders))
        self.assertCountEqual(results, [200, 409])
        for (op, before), status in zip(contenders, results):
            after = self.document(op)
            if status == 409:
                self.assertEqual(after, before)
            else:
                self.assertEqual(after["state"], "running")
                self.assertEqual(datetime.fromisoformat(after["actual_starts_at"]), datetime.fromisoformat(self.stamp(295)))
        running = list(self.erp.list(DOCTYPE, ["name"], [*self.scope, ("resource_id", "=", line), ("state", "=", "running")]))
        self.assertEqual(running, [{"name": contenders[results.index(200)][1]["name"]}])
        print(f"ERPNext simultaneous starts on {line}: {dict(zip((op for op, _ in contenders), results))}; "
              "read-back: exactly one running", flush=True)
        winner, loser = (contenders[results.index(status)][0] for status in (200, 409))
        release = self.stamp(295 + state["planning"]["lines"][line]["cycle_s"])
        self.report(winner, "complete", release, 1)
        self.report(loser, "start", release)
        self.assertEqual(self.document(loser)["state"], "running", "the losing ticket can start after release")

    def reset(self):
        subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                        str(ROOT / "scripts/industrial.ps1"), "-Action", "ResetShift", "-PythonExe", sys.executable,
                        "-Config", str(self.config_path)], cwd=ROOT, check=True)
        state, _ = self.state()
        self.assertFalse(state["executions"] or state["schedules"])
        self.assertEqual(self.arrival(state), "08:10:00")
        print("Reset verified: 0 APS, 0 MES, MAT-ASN-01 restored to 08:10.", flush=True)

    def arrival(self, state):
        return next(row["available_at"] for row in state["planning"]["materials"]["supplies"] if row["id"] == "MAT-ASN-01")

    def test_native_rolling_shift(self):
        baseline, _ = self.state()
        self.assertFalse(baseline["schedules"] or baseline["executions"])
        self.assertEqual(self.arrival(baseline), "08:10:00")
        self.anchor = datetime.fromisoformat(baseline["planning"]["shift_started_at"])
        self.operator = self.erp_user("Manufacturing User")
        self.viewer = self.erp_user()
        self.addCleanup(self.reset)
        self.dispatch()
        initial, _ = self.state()
        self.assertEqual((len(initial["schedules"]), len(initial["executions"])), (48, 48))
        self.names = self.rows()
        locked = self.report_progress()
        self.delay_receipt()
        drift = self.driver._tool("iuos_diagnose")["process_version_drift"]
        self.assertEqual({row["operation_id"] for row in drift},
                         {row["operation_id"] for key, row in initial["executions"].items() if key not in locked})
        as_of = self.stamp(295)
        plan, proof = self.dispatch(as_of)
        updated, elapsed = self.state()
        self.assertEqual(updated["executions"].keys(), initial["executions"].keys())
        self.assertEqual(updated["schedules"].keys(), initial["schedules"].keys())
        self.assertEqual({key: updated["executions"][key] for key in locked}, locked)
        historical = {r["operation_id"] for r in locked.values()}
        for key, allocation in initial["schedules"].items():
            if allocation["operation_id"] in historical:
                self.assertEqual(updated["schedules"][key], allocation)
        self.assertFalse(self.driver._tool("iuos_diagnose")["process_version_drift"])
        self.assertTrue(any(r["starts_at"] != initial["executions"][key]["starts_at"]
                            for key, r in updated["executions"].items() if key not in locked))
        self.check_windows(plan, locked, updated, datetime.fromisoformat(as_of))
        self.check_material(updated, proof)
        self.assertTrue(self.driver.runtime.ring0.verify_audit_chain())
        self.assertEqual(sum(e.action == "approval.committed" for e in self.driver.runtime.ring0.list_audit()), 2)
        print(f"as_of={as_of}, preserved {len(locked)} historical MES records and process revisions, drift=0.", flush=True)
        self.check_concurrent_starts(updated, "W1")
        self.check_concurrent_starts(updated, "W2", ordinary_save=True)
        self.assertLess(elapsed, 2)
