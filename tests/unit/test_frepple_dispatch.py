"""Automotive allocation mapping and native grid session behavior."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from deploy.bootstrap.seed_automotive_frepple import seed_automotive_frepple
from iuos.adapters._frepple_web import FreppleGridWriter
from iuos.adapters.frepple_aps import FreppleApsAdapter
from iuos.adapters.http_client import AdapterError
from iuos.domain import ScheduleAllocation
from tests.unit.test_adapters import ORIGIN
from tests.unit.test_audit_bug_fixes import _make_frepple
from tests.unit.test_automotive_aps_seed import CREDENTIALS, PLANT, _FreppleRest


class FreppleDispatchTests(TestCase):
    def setUp(self):
        self.rows = {}
        self.aps, _ = _make_frepple(self.rows)
        self.job = ScheduleAllocation("primary", "ORD-A", "cut", ("mill",), "2026-12-03T08:00:00+00:00",
                                      "2026-12-03T08:02:00+00:00", 0, 2)

    def test_machining_writes_native_resource_and_batches_order_reads(self):
        self.aps.configure_resources({"legacy-mill": "mill"})
        self.aps.write_allocations([self.job], self.aps.read_versions(["ORD-A"]))
        self.assertEqual(self.rows["primary"]["resources"][0]["resource"], "mill")
        self.aps.transport.calls.clear()
        self.assertEqual(self.aps.read_allocations(["ORD-A", "ORD-B"]), (self.job,))
        self.assertEqual(len(self.aps.transport.calls), 1)

    def test_removed_operation_is_deleted_and_recreated_without_rewriting_split_bookings(self):
        split = replace(self.job, allocation_id="split")
        obsolete = replace(self.job, allocation_id="retired", operation_id="retired-process")
        before = self.aps.write_allocations([self.job, split, obsolete], self.aps.read_versions(["ORD-A"]))
        originals = deepcopy(self.rows)
        prepared = self.aps.prepare_write([self.job], before.after_versions)
        receipt = self.aps.write_allocations([self.job], before.after_versions)
        self.assertEqual(self.rows, {key: originals[key] for key in ("primary", "split")})
        self.assertIsNone(self.aps.recovery_preview(prepared)["retired"]["current"])
        self.aps.compensate(receipt)
        self.assertEqual(set(self.aps.read_allocations(["ORD-A"])), {self.job, split, obsolete})
        self.aps.compensate(receipt)

    def test_native_progress_blocks_removal_before_any_writes(self):
        obsolete = replace(self.job, allocation_id="retired", operation_id="retired-process")
        self.aps.write_allocations([self.job, obsolete], self.aps.read_versions(["ORD-A"]))
        for progress in ({"status": "confirmed"}, {"status": "approved", "quantity_completed": "1.00"}):
            self.rows["retired"].update(progress)
            before = deepcopy(self.rows)
            with self.assertRaises(AdapterError):
                self.aps.write_allocations([self.job], self.aps.read_versions(["ORD-A"]))
            self.assertEqual(self.rows, before)

    def test_failed_shrink_restores_previously_deleted_operations(self):
        obsolete = replace(self.job, allocation_id="first", operation_id="retired-process")
        second = replace(obsolete, allocation_id="second", operation_id="retired-second")
        original = [self.job, obsolete, second]
        self.aps.write_allocations(original, self.aps.read_versions(["ORD-A"]))
        detail = self.aps._detail

        def refuse_second(method, key, body=None):
            if method == "DELETE" and key == "second":
                raise AdapterError("native delete refused")
            return detail(method, key, body)

        with patch.object(self.aps, "_detail", side_effect=refuse_second), self.assertRaises(AdapterError) as caught:
            self.aps.write_allocations([self.job], self.aps.read_versions(["ORD-A"]))
        self.assertFalse(getattr(caught.exception, "recovery_required", False))
        self.assertEqual(set(self.aps.read_allocations(["ORD-A"])), set(original))

    def test_lost_delete_ack_requires_review_before_recreating(self):
        obsolete = replace(self.job, allocation_id="retired", operation_id="retired-process")
        self.aps.write_allocations([self.job, obsolete], self.aps.read_versions(["ORD-A"]))
        detail = self.aps._detail

        def lose_reply(method, key, body=None):
            reply = detail(method, key, body)
            if method == "DELETE" and key == "retired":
                raise AdapterError("connection closed after delete")
            return reply

        with patch.object(self.aps, "_detail", side_effect=lose_reply), self.assertRaises(AdapterError) as caught:
            self.aps.write_allocations([self.job], self.aps.read_versions(["ORD-A"]))
        self.assertTrue(caught.exception.recovery_required)
        receipt = caught.exception.recovery_receipt
        with self.assertRaises(AdapterError):
            self.aps.compensate(receipt)
        self.aps.compensate(receipt, reviewed=self.aps.recovery_preview(receipt))
        self.assertEqual(set(self.aps.read_allocations(["ORD-A"])), {self.job, obsolete})

    def test_reviewed_partial_grid_row_retains_null_window_as_evidence(self):
        from iuos.adapters._frepple_records import _same_fields

        row = dict(reference="partial", startdate=None, enddate=None, resources=[], quantity=1)
        self.assertTrue(_same_fields(row, dict(row)))
        self.assertFalse(_same_fields(row, {**row, "enddate": "2026-12-03T08:03:10+00:00"}))

    def test_scoped_create_update_preview_and_reverse_compensation(self):
        rows = {}
        legacy, _ = _make_frepple(rows)
        aps = FreppleApsAdapter(ORIGIN, transport=legacy.transport, order_prefix=PLANT + ":",
                                operation_prefix=PLANT + ":op:", explicit_quantity=True,
                                resource_aliases={f"{PLANT}:{line}": line for line in ("W1", "W2")})
        alloc = ScheduleAllocation("alloc-v6-w", "SO-01", "W/V06", ("W1",),
                                   "2026-12-03T08:00:45+00:00", "2026-12-03T08:03:10+00:00", 0, 2, quantity=1)
        native = PLANT + ":" + alloc.allocation_id
        empty = aps.read_versions(["SO-01"])
        creation = aps.write_allocations([alloc], empty)
        self.assertEqual((rows[native]["source"], rows[native]["demand"], rows[native]["operation"],
                          rows[native]["resources"][0]["resource"], rows[native]["quantity"]),
                         (f"{PLANT}:SO-01", f"{PLANT}:SO-01", f"{PLANT}:op:W/V06", f"{PLANT}:W1", 1))
        rows["foreign"] = {**rows[native], "reference": "foreign", "source": "other:SO-01"}
        self.assertEqual(aps.read_allocations(), (alloc,))
        moved = replace(alloc, resource_ids=("W2",))
        receipt = aps.write_allocations([moved], creation.after_versions)
        self.assertEqual(set(rows), {native, "foreign"})
        self.assertEqual(rows[native]["resources"][0]["resource"], f"{PLANT}:W2")
        self.assertEqual(aps.read_allocations(["SO-01"]), (moved,))
        preview = aps.recovery_preview(receipt)
        aps.compensate(receipt, reviewed=preview)
        self.assertEqual(aps.read_allocations(["SO-01"]), (alloc,))
        # A new review pins the updated revision after compensating the move.
        aps.compensate(creation, reviewed=aps.recovery_preview(creation))
        self.assertEqual(set(rows), {"foreign"})
        self.assertEqual(aps.read_versions(["SO-01"]), empty)

    def test_operation_seed_is_idempotent_and_supports_both_lines(self):
        scenario = json.loads((Path(__file__).resolve().parents[2] / "deploy/scenarios/automotive_shift.json").read_text("utf8"))
        rest = _FreppleRest()
        orders = {row["id"]: "ERP-" + row["id"] for row in scenario["orders"]}
        with patch("iuos.adapters.http_client.UrllibHttpTransport", return_value=rest):
            for attempt in range(2):
                seed_automotive_frepple(CREDENTIALS, scenario, datetime(2026, 12, 3, tzinfo=UTC), orders)
                if not attempt:
                    first = deepcopy(rest.tables)
        self.assertEqual(rest.tables, first)
        ops = [row for row in rest.tables["operation"] if row["name"].startswith(f"{PLANT}:op:")]
        self.assertEqual(len(ops), 48)
        matches = [row for row in rest.tables["operationresource"] if row["operation"] == f"{PLANT}:op:W/V05"]
        self.assertEqual({row["resource"] for row in matches}, {f"{PLANT}:W1", f"{PLANT}:W2"})
        self.assertEqual(len({row["name"] for row in matches}), 1)
        self.assertEqual([row["resource"] for row in rest.tables["operationresource"]
                          if row["operation"] == f"{PLANT}:op:W/V06"], [f"{PLANT}:W2"])

    def test_grid_session_is_reused_and_only_rejected_request_retried(self):
        grid = FreppleGridWriter(ORIGIN, "u", "p")
        row = dict(reference="r", operation="w", status="approved", source="o", quantity=1, resources=[],
                   startdate="2026-12-03T08:00:45", enddate="2026-12-03T08:03:10")
        with patch.object(grid, "_session", side_effect=[("one", "token"), ("two", "token2")]) as sessions, \
                patch.object(grid, "_upload_csv") as upload, \
                patch("iuos.adapters._frepple_web._post", side_effect=["OK", AdapterError("expired", status=403), "OK"]) as post:
            grid.write(row, create=True)
            grid.write(row, create=False)
        self.assertEqual(sessions.call_count, 2)
        self.assertEqual([call.args[0] for call in post.call_args_list], ["one", "one", "two"])
        upload.assert_called_once_with("one", "token", row)
