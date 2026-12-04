"""Snapshot provenance survives CP-SAT, Z3, operator revalidation and Ring-0 history."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.domain import ApprovalStatus
from iuos.engine import solve_schedule, verify_plan
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start


class SnapshotBinding(TestCase):
    def setUp(self):
        self.enterContext(snapshots_at_shift_start())
        root = Path(__file__).resolve().parents[2]
        self.config = replace(load_config(root / "iuos.toml.example"), state_dir=Path(self.enterContext(TemporaryDirectory())))
        self.ports = build_fake_bundle()
        self.runtime = self.open()
        self.native = self.runtime.sync_snapshot()
        self.coordinator = self.runtime.coordinator

    def open(self):
        runtime = build_runtime(self.config, adapters=self.ports)
        self.addCleanup(runtime.close)
        return runtime

    def prepare(self, consistency="revision_checked"):
        view = replace(self.native, snapshot_id="cut-A", consistency=consistency)
        plan = self.coordinator.register_plan(solve_schedule(view, ["ORD-A"]))
        cert = self.coordinator.register_cert(verify_plan(plan, view))
        return view, plan, cert

    def test_original_cut_survives_fresh_checked_read_and_history_restart(self):
        view, plan, cert = self.prepare()
        self.assertEqual((plan.snapshot_id, cert.snapshot_id), ("cut-A", "cut-A"))
        self.assertFalse(verify_plan(plan, replace(view, snapshot_id="other")).verified)
        with patch.object(self.coordinator, "_sync_graph", return_value=replace(view, snapshot_id="cut-B")):
            ticket = self.coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
        self.assertEqual((ticket.snapshot_id, ticket.consistency), ("cut-A", "revision_checked"))
        self.runtime.close()
        restored = self.open().coordinator.get_ticket(ticket.approval_id)
        self.assertEqual((restored.snapshot_id, restored.status), ("cut-A", ApprovalStatus.EXPIRED))

    def test_unverified_cut_and_changed_head_cannot_dispatch(self):
        _, unverified, refused = self.prepare("unverified")
        self.assertFalse(refused.verified)
        with self.assertRaises(ValueError):
            self.coordinator.stage_dispatch(unverified.plan_id, refused.cert_id)
        view, plan, cert = self.prepare()
        with patch.object(self.coordinator, "_sync_graph", return_value=view):
            ticket = self.coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
        for head in (replace(view, consistency="unverified"), self.native,
                     replace(view, version_tokens={**view.version_tokens, "process:unexpected": "changed"})):
            with self.subTest(head=head.consistency), patch.object(self.coordinator, "_sync_graph", return_value=head):
                with self.assertRaises(ValueError):
                    self.coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
        with patch.object(self.coordinator, "_sync_graph", return_value=replace(view, consistency="unverified")):
            result = self.coordinator.decide(ticket.approval_id, True, "operator")
        self.assertEqual(result.status, ApprovalStatus.ROLLED_BACK)
        self.assertFalse(self.ports.schedule.records)

    def test_native_capture_has_identity_without_claiming_wire_consistency(self):
        plan = solve_schedule(self.native, ["ORD-A"])
        self.assertEqual(plan.snapshot_id, self.native.capture_id)
        self.assertTrue(plan.snapshot_id.startswith("native:"))
        self.assertIsNone(plan.consistency)
