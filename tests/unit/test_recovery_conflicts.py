"""Native adapter recovery must preserve records edited after a failed rollback."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from iuos.adapters import HttpResponse
from iuos.adapters.http_client import OptimisticLockError, ReadBackMismatchError
from iuos.domain import SagaStatus, SagaStepRecord, SagaTransaction, ScheduleAllocation
from iuos.engine import ApprovalCoordinator
from iuos.engine.saga import SagaWalStore, recover_saga
from tests.fakes.industrial import build_fake_bundle
from tests.unit import test_adapters
from tests.unit.test_audit_bug_fixes import _make_frepple


class RecoveryConflictTests(unittest.TestCase):
    def test_legacy_receipt_without_written_fields_requires_explicit_fresh_review(self):
        fixture = test_adapters.FreppleTests()
        fixture.setUp()
        aps, rows = fixture.aps, fixture.rows
        receipt = aps.write_allocations([fixture.wanted], aps.read_versions(["A"]))
        legacy = replace(receipt, after_versions={}, compensation={"allocations": {"P1": None}})
        with self.assertRaises(OptimisticLockError):
            aps.compensate(legacy)
        step = SagaStepRecord("schedule", "schedule", SagaStatus.RECOVERY_REQUIRED, legacy)
        tx = SagaTransaction("legacy", "dispatch", SagaStatus.RECOVERY_REQUIRED, (step,))
        with TemporaryDirectory() as directory:
            wal = SagaWalStore(Path(directory) / "wal.sqlite3")
            wal.create(tx, ("M1",))
            coordinator = ApprovalCoordinator(replace(build_fake_bundle(), schedule=aps), Mock(), wal, "plant")
            staged = coordinator.stage_recovery("legacy", reconcile_records=True)
            self.assertIsNone(staged.record_reconciliation["schedule"]["P1"]["restore"])
            both = coordinator.stage_recovery("legacy", reconcile_records=True, reconcile_control=True)
            self.assertFalse(both.control_reconciliation)
            self.assertEqual(both.record_reconciliation, staged.record_reconciliation)
            rows["P1"].update(quantity="12", lastmodified="new")
            result = coordinator.decide(staged.approval_id, True, "operator")
            self.assertEqual(result.status.value, "recovery_required")
            self.assertEqual(rows["P1"]["quantity"], "12")
            staged = coordinator.stage_recovery("legacy", reconcile_records=True)
            result = coordinator.decide(staged.approval_id, True, "operator")
            self.assertEqual(result.status.value, "rolled_back")
            self.assertFalse(rows)

    def test_grid_and_rest_timeout_reconcile_normalized_frepple_rows(self):
        for grid in (False, True):
            with self.subTest(grid=grid):
                fixture = test_adapters.FreppleTests()
                fixture.setUp()
                adapter, routes = fixture.aps, fixture.http.routes
                def save(row):
                    stored = fixture._put(None, row)
                    stored.update(quantity="11.00000000", quantity_completed="0.00000000",
                                  owner=None, startdate="2026-11-30 09:00:00")
                    stored["resources"][0].update(id=86, quantity="1.00000000")
                if grid:
                    class Grid:
                        def write(self, row, *, create):
                            save(row)
                    adapter._grid = Grid()
                    routes["POST", test_adapters.PLAN] = HttpResponse(500, b"", {})
                else:
                    def lost_reply(_, rows):
                        save(rows[0])
                        raise TimeoutError("committed before timeout")
                    routes["POST", test_adapters.PLAN] = lost_reply
                versions = adapter.read_versions(["A"])
                with patch.object(adapter, "_remove_extra_resources", side_effect=TimeoutError("no response")):
                    with self.assertRaises(TimeoutError) as failure:
                        adapter.write_allocations([fixture.wanted], versions)
                if not grid:
                    # An identical external create and an unacknowledged POST are
                    # indistinguishable. Deletion requires the operator's review.
                    receipt = failure.exception.recovery_receipt
                    self.assertTrue(fixture.rows)
                    with self.assertRaises(OptimisticLockError):
                        adapter.compensate(receipt)
                    adapter.compensate(receipt, reviewed=adapter.recovery_preview(receipt))
                else:
                    self.assertFalse(getattr(failure.exception, "recovery_required", False))
                self.assertFalse(fixture.rows)

    def test_job_card_commit_without_put_response_is_compensated(self):
        adapter, http, card = test_adapters.ErpTests()._mes()
        original, = adapter.read_executions(["A"])
        route = ("PUT", test_adapters.CARDS + "/J1")
        normal = http.routes[route]
        def put(query, body):
            response = normal(query, body)
            if body["workstation"] == "new":
                raise TimeoutError("committed before timeout")
            return response
        http.routes[route] = put
        with self.assertRaises(TimeoutError) as failure:
            adapter.write_executions([replace(original, resource_id="new")], adapter.read_versions(["A"]))
        receipt = failure.exception.recovery_receipt
        with self.assertRaises(OptimisticLockError):
            adapter.compensate(receipt)
        adapter.compensate(receipt, reviewed=adapter.recovery_preview(receipt))
        self.assertEqual(adapter.read_executions(["A"]), (original,))

    def test_job_card_mixed_fields_require_evidence_of_a_partial_write(self):
        for variant in ("success", "legacy_success", "unversioned_failure"):
            with self.subTest(variant=variant):
                adapter, http, card = test_adapters.ErpTests()._mes()
                original, = adapter.read_executions(["A"])
                receipt = adapter.write_executions([replace(original, resource_id="new", process_version="v2")],
                                                   adapter.read_versions(["A"]))
                if variant != "success":
                    evidence = {key: receipt.compensation[key] for key in ("cards", "written")}
                    receipt = replace(receipt, compensation=evidence,
                                      after_versions={} if variant == "unversioned_failure" else receipt.after_versions)
                card.update(workstation="old", modified="external-revision")
                http.routes["PUT", test_adapters.CARDS + "/J1"] = lambda *_: self.fail("Unexpected compensating write")
                with self.assertRaises(OptimisticLockError):
                    adapter.compensate(receipt)
                self.assertEqual(card["custom_iuos_process_version"], "v2")

    def test_failed_frepple_delete_preserves_subsequent_edit_and_handles_legacy_receipt(self):
        rows = {}
        adapter, flags = _make_frepple(rows, corrupt_post=True, fail_delete=True)
        alloc = ScheduleAllocation("A1", "ORD-A", "cut", ("M1",), "2026-12-01T08:00:00+00:00",
                                   "2026-12-01T08:20:00+00:00", 0, 20)
        with self.assertRaises(ReadBackMismatchError) as ctx:
            adapter.write_allocations([alloc], adapter.read_versions(["ORD-A"]))
        receipt = ctx.exception.recovery_receipt
        legacy = replace(receipt, compensation={"allocations": {"A1": None}})
        flags["fail_delete"] = False
        rows["A1"].update(quantity="17", lastmodified="planner-change")
        for candidate in (receipt, legacy):
            with self.subTest(candidate=candidate), self.assertRaises(OptimisticLockError):
                adapter.compensate(candidate)
            self.assertEqual(rows["A1"]["quantity"], "17")
        del rows["A1"]
        adapter.compensate(legacy)

    def test_failed_job_card_restore_preserves_operator_assignment(self):
        adapter, http, card = test_adapters.ErpTests()._mes()
        original, = adapter.read_executions(["A"])

        def put(_, body):
            if body["workstation"] == "old":
                return HttpResponse(503, b"", {})
            card.update(body, workstation="partial", modified="partial-revision")
            return {"data": dict(card)}

        route = ("PUT", test_adapters.CARDS + "/J1")
        http.routes[route] = put
        with self.assertRaises(ReadBackMismatchError) as ctx:
            adapter.write_executions([replace(original, resource_id="new")], adapter.read_versions(["A"]))
        receipt = ctx.exception.recovery_receipt
        legacy = replace(receipt, compensation={"cards": receipt.compensation["cards"]})
        card.update(workstation="operator", modified="operator-revision")
        http.routes[route] = lambda *_: self.fail("Recovery attempted to overwrite a newer assignment")
        for candidate in (receipt, legacy):
            with self.subTest(candidate=candidate), self.assertRaises(OptimisticLockError):
                adapter.compensate(candidate)
            self.assertEqual(card["workstation"], "operator")

    def test_repeated_partial_mes_restore_records_its_own_revision_in_wal(self):
        adapter, http, card = test_adapters.ErpTests()._mes()
        original, = adapter.read_executions(["A"])
        route = ("PUT", test_adapters.CARDS + "/J1")
        normal_put = http.routes[route]

        def partial_put(_, body):
            card.update(body, workstation="partial", modified=card["modified"] + "x")
            return {"data": dict(card)}

        http.routes[route] = partial_put
        with self.assertRaises(ReadBackMismatchError) as ctx:
            adapter.write_executions([replace(original, resource_id="new")], adapter.read_versions(["A"]))
        old = ctx.exception.recovery_receipt
        step = SagaStepRecord("execution", "execution", SagaStatus.RECOVERY_REQUIRED, old)
        tx = SagaTransaction("tx", "approval", SagaStatus.RECOVERY_REQUIRED, (step,))
        bundle = replace(build_fake_bundle(), execution=adapter)
        with TemporaryDirectory() as directory:
            wal = SagaWalStore(Path(directory) / "recovery.sqlite3")
            wal.create(tx, ("M1",))
            recover_saga(tx, bundle, wal)
            remaining = wal.get_transaction("tx")
            self.assertEqual(remaining.status, SagaStatus.RECOVERY_REQUIRED)
            self.assertEqual(remaining.steps[0].receipt.compensation["revisions"]["J1"], card["modified"])
            http.routes[route] = normal_put
            self.assertEqual(recover_saga(remaining, bundle, wal).status, SagaStatus.ROLLED_BACK)
        self.assertEqual(adapter.read_executions(["A"]), (original,))
