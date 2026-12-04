"""POST real station reports to ERPNext, including simultaneous deliveries and read-back."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import os
import subprocess
from threading import Barrier
from unittest import TestCase, skipUnless
from uuid import uuid4

from deploy.bootstrap import seed_discrete as documents
from iuos.adapters.http_client import AdapterError
from tests.integration import test_native_erp_closed_loop as discrete
from tests.integration import test_native_report_concurrency as automotive

PATH = "/api/method/iuos_mes.station_event.record"
LEDGER = """
import json, sys, frappe
ids = json.load(sys.stdin)
assert ids and all(key.startswith("test-") and len(key) == 37 for key in ids)
frappe.init(site="frontend", sites_path="/home/frappe/frappe-bench/sites")
frappe.connect()
try:
    slots = ",".join(["%s"] * len(ids))
    sql = " FROM `iuos_station_event` WHERE event_id IN (" + slots + ")"
    rows = frappe.db.sql("SELECT event_id, receipt" + sql, tuple(ids))
    if sys.argv[1] == "clean":
        frappe.db.sql("DELETE" + sql, tuple(ids))
        frappe.db.commit()
        assert not frappe.db.sql("SELECT event_id" + sql, tuple(ids))
    print(json.dumps({key: json.loads(receipt) for key, receipt in rows}))
finally:
    frappe.destroy()
"""


class Reports:
    def track_events(self):
        self.ids = set()
        self.addCleanup(self.ledger, "clean")

    def ledger(self, mode="read"):
        if not self.ids:
            return {}
        command = ["docker", "exec", "-i", "-w", "/home/frappe/frappe-bench/sites",
                   "iuos-auto-validation-erpnext-backend-1", "/home/frappe/frappe-bench/env/bin/python",
                   "-c", LEDGER, mode]
        output = subprocess.check_output(command, input=json.dumps(sorted(self.ids)), text=True, timeout=20)
        return json.loads(output)

    def event(self, doc, action, stamp):
        key = "test-" + uuid4().hex
        self.ids.add(key)
        native = doc["doctype"] == "Job Card"
        return dict(event_id=key, record_type=doc["doctype"], name=doc["name"], quantity=1, action=action,
                    order_id=doc["work_order"] if native else doc["order_id"], occurred_at=stamp,
                    operation_id=doc["operation"] if native else doc["operation_id"],
                    workstation=doc["workstation"] if native else doc["resource_id"])

    def send(self, event, client=None):
        return (client or self.operator).request("POST", PATH, body=event)["message"]

    def refused(self, body, client=None, status=409):
        def read():
            return self.erp.document("GET", body["record_type"], body["name"])
        before = read()
        with self.assertRaises(AdapterError) as caught:
            self.send(body, client)
        self.assertEqual(caught.exception.status, status)
        self.assertEqual(read(), before)

    def race(self, requests):
        gate = Barrier(len(requests))
        def post(body):
            gate.wait(timeout=10)
            try:
                return 200, self.send(body)
            except AdapterError as exc:
                return exc.status, None
        with ThreadPoolExecutor(len(requests)) as pool:
            return list(pool.map(post, requests))


@skipUnless(os.environ.get("IUOS_RUN_STATION_EVENTS") == "1", "requires iuos-auto-validation")
class JobCardStationEvents(Reports, TestCase):
    def setUp(self):
        self.live = discrete.NativeClosedLoop()
        self.addCleanup(self.live.doCleanups)
        self.live.setUp()
        self.operator, self.erp = self.live.operator, self.live.erp
        self.track_events()

    def test_station_actuals_inventory_and_rolling_plan(self):
        live = self.live
        documents.receipt(self.erp, live.data)
        graph, _ = live.dispatch()
        cards = {(r.order_id, r.operation_id): self.erp.document("GET", "Job Card", r.execution_id)
                 for r in graph.executions.values()}
        release = max(datetime.fromisoformat(r.ends_at) for r in graph.executions.values())
        start = (release - live.anchor) // timedelta(seconds=1) + 10
        stamp = live.stamp(start)
        first, second = live.orders
        a = self.event(cards[first, live.first], "start", stamp)
        b = self.event(cards[second, live.first], "start", stamp)
        after = self.event(cards[first, live.second], "start", stamp)
        self.refused(after)
        self.refused({**a, "workstation": after["workstation"]})
        self.refused(a, live.viewer, 403)
        self.assertFalse(self.ledger())
        [(s1, r1), (s2, r2)] = self.race([a, a])
        self.assertEqual((s1, s2), (200, 200))
        self.assertEqual(r1, r2)
        self.assertEqual(r1["state"], "running")
        self.refused(b)
        self.refused({**a, "quantity": 2})
        finish = self.event(cards[first, live.first], "complete", live.stamp(start + 75))
        finished = self.send(finish)
        saved = self.erp.document("GET", "Job Card", a["name"])
        self.assertEqual((saved["docstatus"], saved["total_completed_qty"], len(saved["time_logs"])), (1, 1, 1))
        self.assertEqual(self.send(a), r1)
        self.assertEqual(self.send(finish), finished)
        self.refused(a, live.viewer, 403)
        self.assertEqual(self.erp.document("GET", "Job Card", a["name"]), saved)
        after = {**after, "occurred_at": live.stamp(start + 80)}
        running = self.send(after)
        documents.issue(self.erp, live.data, 1)
        updated, _ = live.dispatch(start + 110)
        locked = {r.execution_id: r for r in updated.executions.values() if r.assignment_locked()}
        self.assertEqual({k: v.state for k, v in locked.items()}, {a["name"]: "completed", after["name"]: "running"})
        self.assertEqual(locked[a["name"]].actual_ends_at, finish["occurred_at"])
        self.assertEqual(locked[after["name"]].actual_starts_at, after["occurred_at"])
        for record in updated.executions.values():
            if record.execution_id not in locked:
                self.assertGreaterEqual(record.starts_at, live.stamp(start + 110))
        documents.issue(self.erp, live.data, 1)
        self.refused({**b, "occurred_at": live.stamp(start + 120)})
        self.assertEqual(self.ledger(), {r["event_id"]: r for r in (r1, finished, running)})


@skipUnless(os.environ.get("IUOS_RUN_STATION_EVENTS") == "1", "requires iuos-auto-validation")
class DispatchStationEvents(Reports, TestCase):
    def test_competing_station_starts_and_replay(self):
        live = automotive.NativeReportConcurrencyTests()
        self.addCleanup(live.doCleanups)
        live.setUp()
        self.erp, self.operator = live.erp, live.shift.operator
        self.track_events()
        ops = ("W/V05", "W/V07")
        live.dispatch((ops[0], "W1", 0), (ops[1], "W1", 120))
        docs = [live.shift.document(op) for op in ops]
        starts = [self.event(doc, "start", live.shift.stamp(0)) for doc in docs]
        results = self.race(starts)
        self.assertCountEqual([code for code, _ in results], [200, 409])
        win = next(i for i, (code, _) in enumerate(results) if code == 200)
        self.assertEqual(live.shift.document(ops[1-win]), docs[1-win])
        finish = self.event(docs[win], "complete", live.shift.stamp(120))
        completed = self.send(finish)
        self.assertEqual(self.send(starts[win]), results[win][1])
        self.assertEqual(self.send(finish), completed)
        self.assertEqual(self.ledger(), {r["event_id"]: r for r in (results[win][1], completed)})
        rows = {r.operation_id: r for r in live.mes.read_executions()}
        self.assertEqual((rows[ops[win]].state, rows[ops[win]].completed_quantity), ("completed", 1))
        self.assertEqual(rows[ops[1-win]].state, "scheduled")
