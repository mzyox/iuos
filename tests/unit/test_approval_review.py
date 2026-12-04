"""Decision boundaries across operator review, native expiry, and a blocked write."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from iuos.domain import ApprovalStatus
from iuos.engine import ApprovalCoordinator, SagaWalStore, solve_schedule, sync_semantic_graph, verify_plan
from iuos.ring0 import ApprovalTokenExpired, RustRing0Bridge
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start


class ApprovalReviewTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(snapshots_at_shift_start())
        self.adapters = build_fake_bundle()
        self.ring = self.enterContext(RustRing0Bridge())
        wal = SagaWalStore(Path(self.enterContext(TemporaryDirectory())) / "saga.sqlite3")
        self.coordinator = ApprovalCoordinator(self.adapters, self.ring, wal, "plant")
        self.graph = sync_semantic_graph("plant", self.adapters)
        self.plan = self.coordinator.register_plan(solve_schedule(self.graph, ["ORD-A"]))
        self.cert = self.coordinator.register_cert(verify_plan(self.plan, self.graph))

    def stage(self):
        return self.coordinator.stage_dispatch(self.plan.plan_id, self.cert.cert_id)

    def test_review_crossing_two_minutes_keeps_live_verification_valid(self):
        ticket = self.stage()
        reviewed = datetime.fromisoformat(self.graph.synced_at) + timedelta(seconds=145)
        self.assertGreaterEqual(datetime.fromisoformat(self.plan.operations[0].starts_at), reviewed)
        with patch("iuos.engine.approval.sync_semantic_graph", return_value=replace(self.graph, synced_at=reviewed.isoformat())):
            resolved = self.coordinator.decide(ticket.approval_id, True, "operator")
        self.assertEqual(resolved.status, ApprovalStatus.COMMITTED, resolved.decision_note)

    def test_slow_stage_cannot_extend_token_beyond_certified_first_start(self):
        first_start = int(datetime.fromisoformat(self.plan.operations[0].starts_at).timestamp())
        with patch("iuos.engine.approval.time", return_value=first_start - 11):
            ticket = self.stage()
        self.assertEqual(ticket.expires_at_unix, first_start)
        with patch("iuos.engine.approval.time", return_value=first_start):
            with self.assertRaisesRegex(ValueError, "already due"):
                self.stage()

    def test_native_boundary_and_polling_each_publish_expiry_exactly_once(self):
        emitted = []
        self.coordinator.on_resolved = emitted.append
        native, polled = self.stage(), self.stage()
        with patch.object(self.ring, "verify_and_consume_token", side_effect=ApprovalTokenExpired("approval token expired")):
            resolved = self.coordinator.decide(native.approval_id, True, "operator")
        self.assertEqual(resolved.status, ApprovalStatus.EXPIRED)
        with patch("iuos.engine.approval.time", return_value=polled.expires_at_unix):
            tickets = self.coordinator.list_tickets()
            self.coordinator.get_ticket(polled.approval_id)
            self.coordinator.list_tickets()
        self.assertEqual([ticket.status for ticket in tickets], [ApprovalStatus.EXPIRED] * 2)
        self.assertEqual(tuple(emitted), tickets)
        self.assertFalse(self.adapters.schedule.records)

    def test_readers_and_fenced_lease_survive_a_write_past_ticket_expiry(self):
        ticket, entered, release = self.stage(), Event(), Event()
        write = self.adapters.schedule.write_allocations

        def blocked(*args):
            entered.set()
            self.assertTrue(release.wait(5))
            return write(*args)

        with patch.object(self.adapters.schedule, "write_allocations", blocked), ThreadPoolExecutor(2) as pool:
            decision = pool.submit(self.coordinator.decide, ticket.approval_id, True, "operator")
            try:
                self.assertTrue(entered.wait(3))
                with patch("iuos.engine.approval.time", return_value=ticket.expires_at_unix + 300):
                    current, = pool.submit(self.coordinator.list_tickets).result(timeout=1)
                    self.assertEqual(current.status.value, "dispatching")
                lease, = self.ring.lease_status()
                self.assertIsNone(lease.expires_at_unix)
            finally:
                release.set()
            self.assertEqual(decision.result().status, ApprovalStatus.COMMITTED)
        self.assertEqual(self.ring.lease_status(), ())
