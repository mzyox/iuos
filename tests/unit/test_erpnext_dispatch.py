"""Exercise approved MES dispatch and compensation at Frappe's HTTP boundary."""

from copy import deepcopy
from dataclasses import replace
import json
import unittest
from urllib.parse import parse_qs, unquote, urlsplit

from iuos.adapters.erpnext_dispatch import ERPNextDispatchAdapter
from iuos.adapters.http_client import AdapterError, HttpResponse, OptimisticLockError, ReadBackMismatchError
from iuos.domain import ExecutionRecord


DOCTYPE = "IUOS Dispatch Execution"
BASE = "/api/resource/" + DOCTYPE
PLANT = "factory-A"


class DispatchHttp:
    def __init__(self):
        self.rows = {}
        self.sequence = 0
        self.fail = None
        self.schema = True
        self.orders = [
            {"name": "SAL-2026-0097", "custom_iuos_plant_namespace": PLANT, "custom_iuos_order_id": "SO-01",
             "docstatus": 0},
            {"name": "SAL-OTHER", "custom_iuos_plant_namespace": "factory-B", "custom_iuos_order_id": "SO-01",
             "docstatus": 0},
        ]

    def touch(self, row, **changes):
        self.sequence += 1
        row.update(modified=str(self.sequence), **changes)

    def request(self, method, url, headers=None, json_body=None, timeout=10):
        uri = urlsplit(url)
        path = unquote(uri.path)
        body = deepcopy(json_body)
        if self.fail:
            self.fail(method, path, body)
        if path == "/api/method/ping":
            return self.reply({"message": "pong"})
        if path == "/api/method/iuos_mes.api.delete_scheduled" and method == "POST":
            row = self.rows.get(body["name"])
            if (not row or row["plant_namespace"] != body["plant_namespace"]
                    or row["modified"] != body["modified"] or row["state"] != "scheduled"
                    or row["completed_quantity"] or row.get("actual_starts_at")):
                return self.reply({}, 409)
            del self.rows[row["name"]]
            return self.reply({"message": {"name": row["name"]}})
        if path == BASE and not self.schema:
            return self.reply({}, 404)
        if path in (BASE, "/api/resource/Sales Order") and method == "GET":
            filters = json.loads(parse_qs(uri.query).get("filters", ["[]"])[0])
            rows = self.orders if path.endswith("Sales Order") else list(self.rows.values())
            for field, operator, value in filters:
                if operator == "=":
                    rows = [row for row in rows if row[field] == value]
                elif operator == "in":
                    rows = [row for row in rows if row[field] in value]
                elif operator == "!=":
                    rows = [row for row in rows if row[field] != value]
                else:
                    raise AssertionError(operator)
            return self.reply({"data": rows})
        if path == BASE and method == "POST":
            name = body["dispatch_key"]
            if name in self.rows:
                return self.reply({}, 409)
            row = self.rows[name] = {**body, "name": name}
            self.touch(row)
            return self.reply({"data": row})
        name = path.removeprefix(BASE + "/")
        row = self.rows.get(name)
        if row is None:
            return self.reply({}, 404)
        if method == "PUT":
            if row["modified"] != body.pop("modified"):
                return self.reply({}, 417)
            self.touch(row, **body)
        if method == "DELETE":
            raise AssertionError("Unconditional resource deletion")
        return self.reply({"data": row})

    @staticmethod
    def reply(value, status=200):
        return HttpResponse(status, json.dumps(value).encode(), {})


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.http = DispatchHttp()
        self.mes = ERPNextDispatchAdapter("https://erp.test", plant_namespace=PLANT, transport=self.http)
        self.job = ExecutionRecord("execution-01", "SO-01", "W/unit-3", "scheduled", 0, "W1", "v1",
                                   "2026-12-02T08:00:30+08:00", "2026-12-02T08:02:55+08:00", unit_id="unit-3")

    def write(self, *rows):
        return self.mes.write_executions(rows, self.mes.read_versions(["SO-01"]))

    def test_slashes_in_generic_operation_do_not_imply_a_unit(self):
        record = replace(self.job, operation_id="station/operation", unit_id="")
        self.write(record)
        self.assertEqual(self.mes.read_executions(), (record,))

    def test_external_erp_progress_invalidates_the_snapshot_token(self):
        self.write(self.job)
        _, before = self.mes.read_snapshot([self.job.order_id])
        row, = self.http.rows.values()
        self.http.touch(row, state="completed", completed_quantity=1)
        (observed,), after = self.mes.read_snapshot([self.job.order_id])
        self.assertNotEqual(before, after)
        self.assertTrue(observed.assignment_locked())
        self.assertEqual((observed.state, observed.completed_quantity), ("completed", 1))
        self.assertEqual((observed.actual_starts_at, observed.actual_ends_at), ("", ""))

    def test_without_custom_sales_fields_native_names_link_and_unrelated_work_orders_are_allowed(self):
        request = self.http.request
        def standard_only(method, url, headers=None, json_body=None, timeout=10):
            if unquote(urlsplit(url).path).endswith("/Sales Order") and "custom_iuos" in unquote(url):
                return self.http.reply({}, 417)
            return request(method, url, headers, json_body, timeout)

        self.http.request = standard_only
        self.http.orders = [{"name": "SO-01", "docstatus": 1}]
        self.write(self.job)
        generic = replace(self.job, execution_id="unlinked", order_id="work-order")
        self.mes.write_executions((generic,), self.mes.read_versions((generic.order_id,)))
        links = {row["execution_id"]: row["sales_order"] for row in self.http.rows.values()}
        self.assertEqual(links, {self.job.execution_id: "SO-01", generic.execution_id: ""})

    def test_create_update_and_compensate(self):
        versions = self.mes.read_versions(["SO-01"])
        self.mes.prepare_write([self.job], versions)
        self.assertEqual(self.http.rows, {})
        created = self.write(self.job)
        (native,) = self.http.rows.values()
        self.assertEqual((native["sales_order"], native["unit_id"]), ("SAL-2026-0097", "unit-3"))
        self.assertTrue(self.mes.tracks_window)
        self.assertEqual(self.mes.read_executions(), (self.job,))
        moved = replace(self.job, resource_id="W2", process_version="v2", ends_at="2026-12-02T08:03:01+08:00")
        updated = self.write(moved)
        self.assertEqual(self.mes.read_executions(), (moved,))
        self.assertEqual(len(self.http.rows), 1)
        self.mes.compensate(updated)
        self.assertEqual(self.mes.read_executions(), (self.job,))
        with self.assertRaises(OptimisticLockError):
            self.mes.compensate(created)
        self.mes.compensate(created, reviewed=self.mes.recovery_preview(created))
        self.assertEqual(self.mes.read_versions(["SO-01"]), versions)
        self.mes.compensate(created)
        self.assertEqual(self.mes.read_executions(), ())

    def test_plant_isolation_and_sales_order_must_be_unambiguous(self):
        self.write(self.job)
        other = ERPNextDispatchAdapter("https://erp.test", plant_namespace="factory-B", transport=self.http)
        self.assertEqual(other.read_executions(), ())
        other.write_executions([self.job], other.read_versions(["SO-01"]))
        self.assertEqual(sorted(row["sales_order"] for row in self.http.rows.values()), ["SAL-2026-0097", "SAL-OTHER"])
        self.http.orders.append({**self.http.orders[0], "name": "SAL-DUP"})
        with self.assertRaises(AdapterError):
            self.write(replace(self.job, resource_id="W2"))

    def test_optimistic_update_417_does_not_undo_native_edit(self):
        self.write(self.job)
        (native,) = self.http.rows.values()

        def race(method, path, body):
            if method == "PUT":
                self.http.fail = None
                self.http.touch(native, resource_id="manual")

        self.http.fail = race
        with self.assertRaises(OptimisticLockError) as caught:
            self.write(replace(self.job, resource_id="W2"))
        self.assertFalse(getattr(caught.exception, "recovery_required", False))
        self.assertEqual(native["resource_id"], "manual")

    def test_acknowledged_mismatch_rolls_back_all_attempted_rows(self):
        alternate = replace(self.job, execution_id="execution-02", operation_id="P/unit-3")
        original_request = self.http.request

        def mismatched(method, url, headers=None, json_body=None, timeout=10):
            result = original_request(method, url, headers, json_body, timeout)
            if method == "POST" and json_body["execution_id"] == alternate.execution_id:
                name = json_body["dispatch_key"]
                self.http.rows[name]["resource_id"] = "clamped"
                return self.http.reply({"data": self.http.rows[name]})
            return result

        self.http.request = mismatched
        with self.assertRaises(ReadBackMismatchError):
            self.write(self.job, alternate)
        self.assertEqual(self.http.rows, {})

    def test_ambiguous_create_needs_review_and_rejects_stale_review(self):
        original_request = self.http.request

        def missing_ack(method, url, headers=None, json_body=None, timeout=10):
            result = original_request(method, url, headers, json_body, timeout)
            if method == "POST":
                self.http.request = original_request
                raise AdapterError("connection closed after commit")
            return result

        self.http.request = missing_ack
        with self.assertRaises(AdapterError) as caught:
            self.write(self.job)
        self.assertTrue(caught.exception.recovery_required)
        receipt = caught.exception.recovery_receipt
        preview = self.mes.recovery_preview(receipt)
        self.http.touch(next(iter(self.http.rows.values())), resource_id="manual")
        with self.assertRaises(OptimisticLockError):
            self.mes.compensate(receipt, reviewed=preview)
        self.assertEqual(len(self.http.rows), 1)
        self.mes.compensate(receipt, reviewed=self.mes.recovery_preview(receipt))
        self.assertEqual(self.http.rows, {})

    def test_empty_table_and_missing_schema_are_distinct(self):
        self.assertEqual(self.mes.read_executions(), ())
        self.assertTrue(self.mes.health().ready)
        self.http.schema = False
        self.assertFalse(self.mes.health().ready)
        with self.assertRaisesRegex(AdapterError, r"industrial.ps1 -Action Seed"):
            self.mes.read_executions()


