"""Race two independent ERPNext operators on real dispatch documents in the validation plant."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
import os
import subprocess
from threading import Barrier
from unittest import TestCase, skipUnless

from deploy.bootstrap.reset_shift import _dispatch_keys
from iuos.adapters.erpnext_dispatch import DOCTYPE
from iuos.adapters.http_client import AdapterError
from iuos.domain import ExecutionRecord, sha256_hex
from iuos.domain.shift_time import local_shift_start
from tests.integration import test_native_rolling_shift as rolling


HOLD_REPORT = """
import signal
import sys
import frappe

signal.alarm(45)
frappe.init(site="frontend", sites_path="/home/frappe/frappe-bench/sites")
frappe.connect()
try:
    from iuos_mes.api import transition
    operator, name, modified, action, instant = sys.argv[1:]
    frappe.set_user(operator)
    result = transition(name=name, modified=modified, action=action, occurred_at=instant)
    assert result["state"] == ("running" if action == "start" else "completed")
    print("IUOS_UNCOMMITTED", flush=True)
    if sys.stdin.readline().strip() != "COMMIT":
        raise RuntimeError("Test aborted before commit")
    frappe.db.commit()
except BaseException:
    frappe.db.rollback()
    raise
finally:
    frappe.destroy()
"""


@contextmanager
def uncommitted_report(operator, row, action, stamp):
    command = ["docker", "exec", "-i", "-w", "/home/frappe/frappe-bench/sites",
               "iuos-auto-validation-erpnext-backend-1", "../env/bin/python", "-u", "-c", HOLD_REPORT,
               operator, row["name"], row["modified"], action, stamp]

    def wait_for_save(stream):
        output = []
        for line in stream:
            if line.strip() == "IUOS_UNCOMMITTED":
                return
            output.append(line)
        raise AssertionError("ERPNext did not reach the commit barrier: " + "".join(output)[-1800:])

    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding="utf-8", errors="replace") as process, ThreadPoolExecutor(1) as pool:
        try:
            pool.submit(wait_for_save, process.stdout).result(timeout=20)
            yield
            process.stdin.write("COMMIT\n")
            process.stdin.flush()
            if process.wait(timeout=12):
                raise AssertionError("ERPNext commit failed: " + process.stdout.read()[-1800:])
        finally:
            process.stdin.close()  # EOF rolls back if the second request or a read-back failed.
            try:
                process.wait(timeout=6)
            except subprocess.TimeoutExpired:
                process.kill()


@skipUnless(os.environ.get("IUOS_RUN_REPORT_CONCURRENCY") == "1", "requires iuos-auto-validation")
class NativeReportConcurrencyTests(TestCase):
    def setUp(self):
        self.shift = rolling.NativeRollingShiftTests()
        self.addCleanup(self.shift.doCleanups)
        self.shift.setUp()
        runtime = self.shift.driver.runtime
        self.plant = runtime.config.plant_namespace
        self.erp = self.shift.erp
        self.mes = runtime.adapters.execution
        self.aps = runtime.adapters.schedule
        self.assertEqual(_dispatch_keys(self.erp, self.aps, self.plant), ([], []))
        self.scene = runtime.source.read()
        self.shift.anchor = local_shift_start(self.scene)
        self.units = {row["id"]: row for row in self.scene["vehicles"]}
        self.shift.operator = self.shift.erp_user("Manufacturing User")
        self.second = self.shift.erp_user("Manufacturing User")

    def dispatch(self, *assignments):
        records = []
        for operation, equipment, start in assignments:
            stage, unit = operation.split("/")
            order = self.units[unit]["order"]
            duration = self.scene["lines"][equipment if stage == "W" else stage]["cycle_s"]
            execution = "execution-" + sha256_hex((order, operation))
            records.append(ExecutionRecord(execution, order, operation, "scheduled", 0, equipment,
                                           "concurrency-test", self.shift.stamp(start),
                                           self.shift.stamp(start + duration), unit))
        names = {r.operation_id: sha256_hex((self.plant, r.execution_id)) for r in records}
        self.addCleanup(self.reset, set(names.values()))
        versions = self.mes.read_versions(sorted({record.order_id for record in records}))
        self.mes.write_executions(records, versions)
        self.shift.names = self.shift.rows()
        self.assertEqual(self.shift.names, names)

    def reset(self, expected):
        jobs, allocations = _dispatch_keys(self.erp, self.aps, self.plant)
        self.assertFalse(allocations)
        self.assertTrue(set(jobs) <= expected, "Unexpected dispatches in the validation plant")
        if jobs:
            self.erp.request("POST", "/api/method/iuos_mes.api.reset_validation_dispatch",
                             body={"plant_namespace": self.plant})
        self.assertEqual(_dispatch_keys(self.erp, self.aps, self.plant), ([], []))
        print("Validation plant reset: APS=0 MES=0", flush=True)

    def race(self, operations, action, seconds, expected, *, ordinary_save=True):
        before = [self.shift.document(op) for op in operations]
        gate = Barrier(2)
        stamp = self.shift.stamp(seconds)
        starting = action == "start"

        def submit(index):
            doc = before[index]
            client = self.second if index else self.shift.operator
            gate.wait(timeout=10)
            try:
                if index and ordinary_save:
                    fields = (dict(state="running", actual_starts_at=stamp) if starting else
                              dict(state="completed", actual_ends_at=stamp, completed_quantity=1))
                    client.document("PUT", DOCTYPE, doc["name"], dict(modified=doc["modified"], **fields))
                else:
                    self.shift.report(operations[index], action, stamp, client=client, doc=doc)
            except AdapterError as exc:
                return exc.status
            return 200

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(submit, range(2)))
        modes = ("POST", "PUT" if ordinary_save else "POST")
        print(f"{action} at {stamp}: " + ", ".join(
            f"{mode} {op} on {row['resource_id']} HTTP {status}"
            for mode, op, row, status in zip(modes, operations, before, statuses)), flush=True)
        self.assertCountEqual(statuses, expected)
        for op, previous, status in zip(operations, before, statuses):
            current = self.shift.document(op)
            if status == 409:
                self.assertEqual(current, previous)
                continue
            self.assertEqual(current["resource_id"], previous["resource_id"])
            self.assertNotEqual(current["modified"], previous["modified"])
            self.assertEqual(current["state"], "running" if starting else "completed")
            self.assertEqual(current["completed_quantity"], 0 if starting else 1)
            actual = current["actual_starts_at" if starting else "actual_ends_at"]
            self.assertEqual(datetime.fromisoformat(actual), datetime.fromisoformat(stamp))
            if not starting:
                self.assertEqual(current["actual_starts_at"], previous["actual_starts_at"])
        return dict(zip(operations, statuses))

    def test_only_one_start_per_machine(self):
        self.dispatch(("W/V05", "W1", 0), ("W/V07", "W1", 120))
        results = self.race(("W/V05", "W/V07"), "start", 0, [200, 409])
        winner, loser = (next(op for op, code in results.items() if code == status) for status in (200, 409))
        self.shift.reject(loser, "occupied W1", lambda: self.shift.report(loser, "start", self.shift.stamp(1)))
        self.shift.report(winner, "complete", self.shift.stamp(120), 1)
        self.shift.report(loser, "start", self.shift.stamp(120))
        self.assertEqual(self.shift.document(loser)["state"], "running")

    def test_distinct_equipment_same_order_can_start_and_complete_concurrently(self):
        self.dispatch(("W/V05", "W1", 0), ("W/V06", "W2", 0))
        self.assertEqual(self.shift.document("W/V05")["sales_order"], self.shift.document("W/V06")["sales_order"])
        operations = ("W/V05", "W/V06")
        self.race(operations, "start", 0, [200, 200])
        self.race(operations, "complete", 150, [200, 200])

    def test_second_device_commits_while_first_transaction_is_still_open(self):
        self.dispatch(("W/V05", "W1", 0), ("W/V06", "W2", 0))
        operator = self.shift.operator.request("GET", "/api/method/frappe.auth.get_logged_user")["message"]
        for action, state, seconds in (("start", "running", 0), ("complete", "completed", 150)):
            first = self.shift.document("W/V05")
            second = self.shift.document("W/V06")
            stamp = self.shift.stamp(seconds)
            fields = (dict(actual_starts_at=stamp) if action == "start" else
                      dict(actual_ends_at=stamp, completed_quantity=1))
            with uncommitted_report(operator, first, action, stamp):
                self.second.document("PUT", DOCTYPE, second["name"],
                                     dict(modified=second["modified"], state=state, **fields))
                self.assertEqual(self.shift.document("W/V06")["state"], state)
                self.assertEqual(self.shift.document("W/V05"), first)
                print(f"Before W1 {action} commit: W1={first['state']}, W2={state} via HTTP PUT", flush=True)
            for op in ("W/V05", "W/V06"):
                self.assertEqual(self.shift.document(op)["state"], state)
            print(f"After W1 {action} commit: W1={state}, W2={state}", flush=True)

    def check_stock(self):
        materials = self.scene["materials"]
        self.assertEqual(materials["requirements"], [
            dict(item="PACK-STD", stage="A", option="battery", consume_at="start", quantity=1)])
        self.assertEqual([(row["item"], row["available_s"], row["quantity"]) for row in materials["supplies"]],
                         [("PACK-STD", 0, 2), ("PACK-STD", 600, 3)])
        for unit in ("V02", "V03", "V07"):
            self.assertIn("battery", self.units[unit]["options"])

    def finish(self, op, start, end):
        self.shift.report(op, "start", self.shift.stamp(start))
        self.shift.report(op, "complete", self.shift.stamp(end), 1)

    def test_two_shared_issues_fit_opening_stock(self):
        self.check_stock()
        # A2 exists only on the isolated validation dispatch, leaving the source line catalog intact.
        self.dispatch(("P/V02", "P", 0), ("A/V02", "A", 210), ("A/V03", "A2", 210))
        self.finish("P/V02", 0, 135)
        self.race(("A/V02", "A/V03"), "start", 210, [200, 200], ordinary_save=False)
        print("PACK-STD opening=2, concurrent issues=2, balance=0", flush=True)

    def test_two_machines_compete_for_last_pack(self):
        self.check_stock()
        self.dispatch(("A/V03", "A", 0), ("P/V02", "P", 0), ("W/V07", "W1", 0),
                      ("P/V07", "P", 210), ("A/V02", "A", 435), ("A/V07", "A2", 600))
        self.finish("A/V03", 0, 150)
        self.finish("P/V02", 0, 135)
        self.finish("W/V07", 0, 120)
        self.finish("P/V07", 210, 345)
        results = self.race(("A/V02", "A/V07"), "start", 435, [200, 409])
        loser = next(op for op, code in results.items() if code == 409)
        assemblies = [r for r in self.mes.read_executions() if r.operation_id.startswith("A/")]
        self.assertCountEqual([r.state for r in assemblies], ["completed", "running", "scheduled"])
        self.shift.reject(loser, "PACK-STD exhausted before delivery",
                          lambda: self.shift.report(loser, "start", self.shift.stamp(599)))
        self.shift.report(loser, "start", self.shift.stamp(600))
        saved = self.shift.document(loser)
        self.assertEqual(saved["state"], "running")
        self.assertEqual(datetime.fromisoformat(saved["actual_starts_at"]), datetime.fromisoformat(self.shift.stamp(600)))
        print("PACK-STD opening=2, completed issue=1, concurrent issue=1, balance=0; "
              "08:10 receipt=3, delayed issue=1, balance=2", flush=True)
