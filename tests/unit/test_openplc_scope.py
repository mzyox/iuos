"""Protect unselected equipment and later controller edits during dispatch and recovery."""

from dataclasses import replace
from base64 import b64encode
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

from iuos.adapters import OpenPlcAdapter, OptimisticLockError
from iuos.domain import SagaStatus, SagaStepRecord, SagaTransaction, WorkOrder, WriteReceipt
from iuos.engine import ApprovalCoordinator, solve_schedule, sync_semantic_graph, verify_plan
from iuos.engine.saga import SagaWalStore, dispatch_targets
from iuos.engine.st_codegen import plc_resources, prove_st_interlocks, split_plc_programs
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start
from tests.unit import test_adapters
from deploy.bootstrap.compile_openplc import DEFAULT_MODBUS


IDLE_PROGRAM = "PROGRAM IdleCell\nVAR Idle : BOOL; END_VAR\nIdle := TRUE;\nEND_PROGRAM\n"


class OpenPlcScopeTests(TestCase):
    def setUp(self):
        self.server = test_adapters.OpenPlcTests()
        self.server.setUp()
        self.plc = OpenPlcAdapter(test_adapters.ORIGIN, transport=self.server.http, modbus=self.server.modbus,
                                  resource_ids=("M1", "M2", "M3"))

    def _load_project(self, source, extras=None):
        def package(files):
            data = BytesIO()
            with ZipFile(data, "w") as archive:
                for name, value in files.items():
                    archive.writestr(name, value)
            return data.getvalue()
        def compiled(text, prior):
            return package({"conf/modbus_slave.json": json.dumps(DEFAULT_MODBUS), "program.st": text})
        clean = compiled(source, None)
        installed = (package({"conf/modbus_slave.json": json.dumps(DEFAULT_MODBUS), "program.st": source,
                              **extras}) if extras else clean)
        self.server.snapshot = b64encode(package({"program.st": source, "program.zip": installed})).decode()
        return compiled

    def test_partial_cell_certificate_proves_standby_and_stages_full_project(self):
        self.enterContext(snapshots_at_shift_start())
        compiler = self.enterContext(patch.object(self.plc._program, "compile", side_effect=self._load_project(IDLE_PROGRAM)))
        adapters = replace(build_fake_bundle(orders=[WorkOrder("A", "part", 1, "PROC-A", "")]), control=self.plc)
        graph = sync_semantic_graph("plant", adapters)
        coordinator = ApprovalCoordinator(adapters, Mock(), Mock(), "plant")
        plan = coordinator.register_plan(solve_schedule(graph, ["A"]))
        cert = coordinator.register_cert(verify_plan(plan, graph, include_plc_codegen=True))
        self.assertTrue(cert.verified)
        ticket = coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
        self.assertIn("M2", ticket.standby_resources)
        self.assertEqual(set(dispatch_targets(plan, cert)[1]), {"M1", "M2", "M3"})
        for rid, program in split_plc_programs(ticket.structured_text, plc_resources(plan, graph)):
            self.assertEqual(prove_st_interlocks(program, require_stopped=True)[0], rid in ticket.standby_resources)
        self.assertFalse(self.server.uploads)
        coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
        self.assertEqual(compiler.call_count, 1)
        self._load_project(ticket.structured_text)
        graph = sync_semantic_graph("plant", adapters)
        next_plan = coordinator.register_plan(solve_schedule(graph, ["A"]))
        next_cert = coordinator.register_cert(verify_plan(next_plan, graph, include_plc_codegen=True))
        self.assertTrue(coordinator.stage_dispatch(next_plan.plan_id, next_cert.cert_id).standby_resources)
        self.assertEqual(compiler.call_count, 2)
        cert = coordinator.register_cert(verify_plan(next_plan, graph))
        ticket = coordinator.stage_dispatch(next_plan.plan_id, cert.cert_id)
        self.assertEqual(ticket.status.value, "pending")

    def test_partial_dispatch_rejects_custom_source_and_hidden_package_configuration(self):
        self.enterContext(snapshots_at_shift_start())
        for source, extras in (("PROGRAM Known\nVAR speed AT %MW2 : INT; END_VAR\nEND_PROGRAM\n", {}),
                               (IDLE_PROGRAM, {"plugins/fieldbus.json": "{}"}),
                               (IDLE_PROGRAM, {"conf/modbus_slave.json": json.dumps({**DEFAULT_MODBUS, "hardware": {}})})):
            with self.subTest(source=source, extras=extras), patch.object(
                self.plc._program, "compile", side_effect=self._load_project(source, extras)
            ):
                bundle = replace(build_fake_bundle(), control=self.plc)
                graph = sync_semantic_graph("plant", bundle)
                coordinator = ApprovalCoordinator(bundle, Mock(), Mock(), "plant")
                plan = coordinator.register_plan(solve_schedule(graph, ["ORD-A"]))
                cert = coordinator.register_cert(verify_plan(plan, graph, include_plc_codegen=True))
                with self.assertRaisesRegex(ValueError, "partial dispatch|Partial dispatch"):
                    coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
                self.assertFalse(coordinator.list_tickets())
                self.assertFalse(self.server.uploads)
                self.assertFalse(bundle.schedule.records)
                self.assertFalse(bundle.execution.records)

    def test_explicit_review_binds_unknown_project_and_requires_new_review_after_change(self):
        plc = self.server.plc
        before = plc.read_control()[0].program_version
        self.server.corrupt = True
        with patch.object(plc._program, "compile", return_value=b"package new ST"):
            with self.assertRaises(Exception) as interrupted:
                plc.apply_program("M1", self.server.changed, before)
        receipt = interrupted.exception.recovery_receipt
        step = SagaStepRecord("control:M1", "control", SagaStatus.RECOVERY_REQUIRED, receipt)
        tx = SagaTransaction("tx", "dispatch", SagaStatus.RECOVERY_REQUIRED, (step,))
        bundle = replace(build_fake_bundle(), control=plc)
        with TemporaryDirectory() as directory:
            wal = SagaWalStore(Path(directory) / "wal.sqlite3")
            wal.create(tx, ("M1",))
            ring = Mock()
            ring.lease_status.return_value = (ring.acquire_leases.return_value,)
            coordinator = ApprovalCoordinator(bundle, ring, wal, "plant")
            review = coordinator.stage_recovery("tx", reconcile_control=True)
            observed = review.control_reconciliation["control:M1"]
            self.assertEqual(observed["restore"], before)
            self.assertEqual(observed["observed"], plc.read_control()[0].program_version)
            self.server.snapshot = self.server._snapshot("edited after review")
            rejected = coordinator.decide(review.approval_id, True, "operator")
            self.assertEqual(rejected.status.value, "recovery_required")
            self.assertEqual(self.server.uploads, [self.server.changed])
            self.assertEqual(wal.get_transaction("tx").status, SagaStatus.RECOVERY_REQUIRED)
            with self.assertRaises(OptimisticLockError):
                plc.compensate(receipt, reviewed=observed)
            review = coordinator.stage_recovery("tx", reconcile_control=True)
            result = coordinator.decide(review.approval_id, True, "operator")
            self.assertEqual(result.status.value, "rolled_back")
            self.assertEqual(plc.read_control()[0].program_version, before)

    def test_legacy_recovery_receipt_cannot_overwrite_external_program(self):
        plc = self.server.plc
        version = plc.read_control()[0].program_version
        with patch.object(plc._program, "compile", return_value=b"package new ST"):
            receipt = plc.apply_program("M1", self.server.changed, version)
        legacy = WriteReceipt(receipt.adapter, receipt.before_versions, {}, receipt.compensation)
        self.server.snapshot = self.server._snapshot("later controller project")
        with self.assertRaises(OptimisticLockError):
            plc.compensate(legacy)
        self.assertEqual(self.server.uploads, [self.server.changed])

    def test_failure_receipt_restores_only_the_attempted_version(self):
        plc = self.server.plc
        version = plc.read_control()[0].program_version
        upload = plc._program.upload

        def interrupted(headers, source, package, running):
            if source == self.server.original:
                raise RuntimeError("temporary restore outage")
            upload(headers, source, package, running)
            raise RuntimeError("response interrupted")

        with patch.object(plc._program, "compile", return_value=b"package new ST"), \
                patch.object(plc._program, "upload", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "response interrupted") as error:
                plc.apply_program("M1", self.server.changed, version)
        receipt = error.exception.recovery_receipt
        self.assertEqual(receipt.after_versions["M1"], plc.read_control()[0].program_version)
        attempted_snapshot = self.server.snapshot
        self.server.snapshot = self.server._snapshot("later controller project")
        with self.assertRaises(OptimisticLockError):
            plc.compensate(receipt)
        self.server.snapshot = attempted_snapshot
        plc.compensate(receipt)
        self.assertEqual(plc.read_control()[0].program_version, version)
