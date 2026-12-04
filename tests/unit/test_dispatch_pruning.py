"""A shorter plan deletes only untouched dispatches and can reverse the deletion."""

from dataclasses import replace
from unittest import TestCase

from iuos.adapters.erpnext_dispatch import ERPNextDispatchAdapter
from iuos.adapters.http_client import AdapterError, OptimisticLockError
from iuos.domain import ExecutionRecord, WriteReceipt
from iuos.adapters._values import plain_json
from tests.unit.test_erpnext_dispatch import DispatchHttp, PLANT


class DispatchPruningTests(TestCase):
    def setUp(self):
        self.http = DispatchHttp()
        self.mes = ERPNextDispatchAdapter("https://erp.test", plant_namespace=PLANT, transport=self.http)
        self.keep = ExecutionRecord("keep", "SO-01", "op1", "scheduled", 0, "M", "v1",
                                    "2026-12-02T08:00:01+08:00", "2026-12-02T08:06:01+08:00")
        self.old = replace(self.keep, execution_id="obsolete", operation_id="op2")
        self.fixed = replace(self.keep, execution_id="fixed", operation_id="op3", resource_id="other")
        self.write(self.keep, self.old, self.fixed)
        fixed = next(row for row in self.http.rows.values() if row["execution_id"] == "fixed")
        self.http.touch(fixed, state="running", actual_starts_at=self.fixed.starts_at)
        self.fixed = replace(self.fixed, state="running", actual_starts_at=self.fixed.starts_at)

    def write(self, *records):
        return self.mes.write_executions(records, self.mes.read_versions(["SO-01"]))

    def test_prune_recreates_missing_scheduled_row_without_touching_running_record(self):
        receipt = self.write(self.keep)
        self.assertCountEqual(self.mes.read_executions(), [self.keep, self.fixed])
        change, = receipt.compensation["original"]
        self.assertIsNone(receipt.compensation["intended"][change])
        self.assertIsNone(self.mes.recovery_preview(receipt)[change]["current"])
        self.mes.compensate(receipt)
        self.mes.compensate(receipt)
        self.assertCountEqual(self.mes.read_executions(), [self.keep, self.fixed, self.old])

    def test_ambiguous_delete_requires_review_instead_of_blind_recreation(self):
        request = self.http.request
        def disconnected(method, url, *args):
            result = request(method, url, *args)
            if method == "POST" and url.endswith(".delete_scheduled"):
                raise AdapterError("lost acknowledgement")
            return result
        self.http.request = disconnected
        with self.assertRaises(AdapterError) as failure:
            self.write(self.keep)
        self.assertTrue(failure.exception.recovery_required)
        receipt = failure.exception.recovery_receipt
        with self.assertRaises(OptimisticLockError):
            self.mes.compensate(receipt)
        self.mes.compensate(receipt, reviewed=self.mes.recovery_preview(receipt))
        self.assertCountEqual(self.mes.read_executions(), [self.old, self.fixed, self.keep])

    def test_legacy_receipt_compensation_supplies_empty_actual_fields(self):
        receipt = self.write(replace(self.keep, process_version="v2"), self.old, self.fixed)
        data = plain_json(receipt.compensation)
        for field in ("original", "intended", "written"):
            for row in data[field].values():
                row.pop("actual_starts_at", None)
                row.pop("actual_ends_at", None)
        legacy = WriteReceipt("execution", receipt.before_versions, receipt.after_versions, data)
        self.mes.compensate(legacy)
        self.assertCountEqual(self.mes.read_executions(), [self.old, self.fixed, self.keep])

    def test_external_start_before_final_get_restores_prior_update(self):
        old = next(row for row in self.http.rows.values() if row["execution_id"] == self.old.execution_id)
        def race(method, path, body):
            if method == "GET" and path.endswith("/" + old["name"]):
                self.http.fail = None
                self.http.touch(old, state="running", actual_starts_at=self.old.starts_at)
        self.http.fail = race
        with self.assertRaises(OptimisticLockError):
            self.write(replace(self.keep, resource_id="replacement"))
        expected = replace(self.old, state="running", actual_starts_at=self.old.starts_at)
        self.assertCountEqual(self.mes.read_executions(), [self.keep, self.fixed, expected])

    def test_start_committed_after_final_get_conflicts_inside_delete(self):
        old = next(row for row in self.http.rows.values() if row["execution_id"] == self.old.execution_id)
        def race(method, path, body):
            if method == "POST" and path.endswith(".delete_scheduled") and body["name"] == old["name"]:
                self.assertEqual(body["modified"], old["modified"])
                self.http.fail = None
                self.http.touch(old, state="running", actual_starts_at=self.old.starts_at)
        self.http.fail = race
        with self.assertRaises(OptimisticLockError):
            self.write(replace(self.keep, resource_id="replacement"))
        expected = replace(self.old, state="running", actual_starts_at=self.old.starts_at)
        self.assertCountEqual(self.mes.read_executions(), [self.keep, self.fixed, expected])

    def test_failed_second_delete_recreates_first_with_same_identity(self):
        second = replace(self.old, execution_id="also-obsolete", operation_id="op4")
        self.write(self.keep, self.old, self.fixed, second)
        name = next(row["name"] for row in self.http.rows.values() if row["execution_id"] == second.execution_id)
        def fail(method, path, body):
            if method == "POST" and path.endswith(".delete_scheduled") and body["name"] == name:
                raise AdapterError("Delete refused")
        self.http.fail = fail
        with self.assertRaisesRegex(AdapterError, "Delete refused"):
            self.write(self.keep)
        self.assertCountEqual(self.mes.read_executions(), [self.keep, self.fixed, self.old, second])
