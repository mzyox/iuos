"""Approval and WAL integration tests using the compiled Ring-0 DLL."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from iuos.domain import ApprovalStatus, SagaStatus, SagaStepRecord, SagaTransaction, ScheduleAllocation
from iuos.engine import ApprovalCoordinator, SagaWalStore, diagnose_graph, solve_schedule, sync_semantic_graph, verify_plan
from iuos.ring0 import Ring0Error, RustRing0Bridge
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start


class ApprovalSagaTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(snapshots_at_shift_start())
        self.adapters = build_fake_bundle()
        self.events = self.adapters.schedule.events
        self.ring0 = self.enterContext(RustRing0Bridge())
        root = Path(__file__).resolve().parents[2]
        temp = Path(self.enterContext(TemporaryDirectory(dir=root / ".tmp")))
        self.wal = SagaWalStore(temp / "saga.sqlite3")
        self.coordinator = ApprovalCoordinator(self.adapters, self.ring0, self.wal, "plant")
        self.graph = sync_semantic_graph("plant", self.adapters)
        self.plan = self.coordinator.register_plan(solve_schedule(self.graph, ["ORD-A"]))
        self.cert = self.coordinator.register_cert(verify_plan(self.plan, self.graph, include_plc_codegen=True))
        self.events.clear()

    def stage(self):
        return self.coordinator.stage_dispatch(self.plan.plan_id, self.cert.cert_id, reason="shift change")

    def decide(self, ticket, approved=True):
        return self.coordinator.decide(ticket.approval_id, approved, "operator", "decision recorded")

    def mutations(self):
        return [event for event in self.events if not event.endswith(".read")]

    def test_staging_only_reads_adapters_and_audits_pending_ticket(self):
        ticket = self.stage()
        self.assertEqual(ticket.status, ApprovalStatus.PENDING)
        self.assertEqual(ticket.change_digest, self.cert.change_digest)
        self.assertEqual(self.coordinator.get_ticket(ticket.approval_id), ticket)
        self.assertEqual(self.coordinator.list_tickets(), (ticket,))
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.ring0.lease_status(), ())
        entry, = self.ring0.list_audit()
        self.assertEqual((entry.action, entry.subject_id), ("approval.staged", ticket.approval_id))
        self.assertTrue(self.ring0.verify_audit_chain())

    def test_rejection_does_not_contact_adapters(self):
        ticket = self.stage()
        self.events.clear()
        rejected = self.decide(ticket, False)
        self.assertEqual(rejected.status, ApprovalStatus.REJECTED)
        self.assertEqual(self.events, [])
        self.assertIsNone(rejected.tx_id)
        self.assertEqual(self.ring0.list_audit()[-1].action, "approval.rejected")

    def test_approval_commits_aps_mes_and_plc_and_persists_readback_receipts(self):
        ticket = self.stage()
        self.events.clear()
        committed = self.decide(ticket)
        self.assertEqual(committed.status, ApprovalStatus.COMMITTED, committed.decision_note)
        event_sequence = ["schedule.write", "schedule.read", "execution.write", "execution.read",
                          "control.write", "control.read", "control.write", "control.read"]
        self.assertEqual(self.events[self.events.index("schedule.write"):], event_sequence)
        self.assertEqual(set(self.adapters.control.programs), {"M1", "M3"})
        self.assertEqual(len(self.adapters.schedule.records), 2)
        self.assertEqual(len(self.adapters.execution.records), 2)
        reopened = SagaWalStore(self.wal.db_path)
        transaction = reopened.get_transaction(committed.tx_id)
        self.assertEqual(transaction.status, SagaStatus.COMMITTED)
        self.assertEqual(tuple(step.receipt for step in transaction.steps), committed.receipts)
        self.assertTrue(all(step.status == SagaStatus.COMMITTED for step in transaction.steps))
        with closing(sqlite3.connect(self.wal.db_path)) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone(), ("wal",))
        staged, accepted, resolved = self.ring0.list_audit()
        self.assertEqual(accepted.action, "approval.dispatching")
        self.assertEqual(resolved.action, "approval.committed")
        self.assertEqual(accepted.prev_hash, staged.entry_hash)
        self.assertEqual(resolved.prev_hash, accepted.entry_hash)
        self.assertTrue(self.ring0.verify_audit_chain())
        self.assertEqual(self.ring0.lease_status(), ())
        self.assertEqual(diagnose_graph(sync_semantic_graph("plant", self.adapters))["process_version_drift"], [])

    def test_machine_overheating_after_stage_aborts_before_any_write(self):
        ticket = self.stage()
        self.adapters.telemetry.samples["M1"] = replace(self.adapters.telemetry.samples["M1"],
                                                        measurements={"spindle_temp_c": 85})
        rolled_back = self.decide(ticket)
        self.assertEqual(rolled_back.status, ApprovalStatus.ROLLED_BACK)
        self.assertIn("Live verification failed (SAT)", rolled_back.decision_note)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.ring0.lease_status(), ())

    def test_optimistic_versions_are_checked_at_stage_and_again_at_decision(self):
        self.adapters.schedule.versions["ORD-A"] = 1
        with self.assertRaisesRegex(ValueError, "Stale optimistic version"):
            self.stage()
        self.assertEqual(self.coordinator.list_tickets(), ())
        self.adapters.schedule.versions["ORD-A"] = 0
        ticket = self.stage()
        self.adapters.execution.versions["ORD-A"] = 1
        self.assertEqual(self.decide(ticket).status, ApprovalStatus.ROLLED_BACK)
        self.assertEqual(self.mutations(), [])

    def test_staging_rejects_a_forged_certificate(self):
        forged = self.coordinator.register_cert(replace(self.cert, cert_id="forged", change_digest="0" * 64))
        with self.assertRaisesRegex(ValueError, "differ from the approved certificate"):
            self.coordinator.stage_dispatch(self.plan.plan_id, forged.cert_id)
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.ring0.list_audit(), ())

    def test_mes_write_failure_compensates_aps(self):
        ticket = self.stage()
        self.adapters.execution.fail_write = True
        result = self.decide(ticket)
        self.assertEqual(result.status, ApprovalStatus.ROLLED_BACK)
        self.assertEqual(self.mutations(), ["schedule.write", "execution.write", "schedule.compensate"])
        self.assertFalse(self.adapters.schedule.records)
        self.assertFalse(self.adapters.execution.records)
        transaction = self.wal.get_transaction(result.tx_id)
        self.assertEqual(transaction.status, SagaStatus.ROLLED_BACK)
        self.assertIn("write failure", transaction.steps[1].error)

    def test_plc_readback_mismatch_compensates_its_write_then_mes_and_aps(self):
        ticket = self.stage()
        self.adapters.control.mismatch_readback = True
        result = self.decide(ticket)
        self.assertEqual(result.status, ApprovalStatus.ROLLED_BACK)
        self.assertEqual(self.mutations(), ["schedule.write", "execution.write", "control.write",
                                           "control.compensate", "execution.compensate", "schedule.compensate"])
        self.assertFalse(self.adapters.control.programs)
        self.assertFalse(self.adapters.execution.records)
        self.assertFalse(self.adapters.schedule.records)
        self.assertIn("read-back mismatch", self.wal.get_transaction(result.tx_id).steps[2].error)

    def test_optimistic_write_conflict_compensates_prior_step(self):
        ticket = self.stage()
        self.adapters.execution.conflict = True
        result = self.decide(ticket)
        self.assertEqual(result.status, ApprovalStatus.ROLLED_BACK)
        self.assertEqual(self.mutations(), ["schedule.write", "execution.write", "schedule.compensate"])
        self.assertIn("optimistic lock conflict", self.wal.get_transaction(result.tx_id).steps[1].error)

    def test_compensation_failure_is_recoverable_only_after_new_approval(self):
        ticket = self.stage()
        self.adapters.execution.fail_write = True
        self.adapters.schedule.fail_compensation = True
        result = self.decide(ticket)
        self.assertEqual(result.status, ApprovalStatus.RECOVERY_REQUIRED)
        transaction = self.wal.get_transaction(result.tx_id)
        self.assertEqual(transaction.steps[0].status, SagaStatus.RECOVERY_REQUIRED)
        self.assertTrue(self.adapters.schedule.records)
        self.events.clear()
        recovery = self.coordinator.stage_recovery(result.tx_id)
        self.assertEqual(recovery.status, ApprovalStatus.PENDING)
        self.assertEqual(self.events, [])
        self.adapters.schedule.fail_compensation = False
        result = self.decide(recovery)
        self.assertEqual(result.status, ApprovalStatus.ROLLED_BACK)
        self.assertEqual(self.events, ["schedule.compensate"])
        self.assertFalse(self.adapters.schedule.records)
        self.assertEqual(self.wal.get_transaction(result.tx_id).status, SagaStatus.ROLLED_BACK)

    def test_interrupted_saga_requires_a_recorded_write_outcome_for_recovery(self):
        op = self.plan.operations[0]
        allocation = ScheduleAllocation("interrupted-allocation", op.order_id, op.operation_id, op.resource_ids,
                                        op.starts_at, op.ends_at, op.start_min, op.end_min)
        committed_receipt = self.adapters.schedule.write_allocations((allocation,), {op.order_id: "0"})
        steps = (SagaStepRecord("schedule", "schedule", SagaStatus.COMMITTED, committed_receipt),
                 SagaStepRecord("execution", "execution", SagaStatus.RUNNING))
        interrupted = SagaTransaction("interrupted", "original", SagaStatus.RUNNING, steps)
        self.wal.create(interrupted, ("M1",))
        with self.assertRaisesRegex(ValueError, "Write outcome is unknown"):
            self.coordinator.stage_recovery(interrupted.tx_id)
        interrupted = replace(interrupted, steps=(steps[0], replace(steps[1], status=SagaStatus.PENDING)))
        self.wal.update(interrupted)
        self.events.clear()
        recovery = self.coordinator.stage_recovery(interrupted.tx_id)
        self.assertEqual(self.events, [])
        self.assertEqual(self.decide(recovery).status, ApprovalStatus.ROLLED_BACK)
        self.assertEqual(self.events, ["schedule.compensate"])
        self.assertFalse(self.adapters.schedule.records)

    def test_approval_status_and_hmac_both_block_replay(self):
        ticket = self.stage()
        with patch.object(self.ring0, "verify_and_consume_token", wraps=self.ring0.verify_and_consume_token) as verify:
            self.assertEqual(self.decide(ticket).status, ApprovalStatus.COMMITTED)
            verify.assert_called_once()
            binding = verify.call_args.args
        self.events.clear()
        with self.assertRaisesRegex(ValueError, "already resolved"):
            self.decide(ticket)
        with self.assertRaisesRegex(Ring0Error, "replay"):
            self.ring0.verify_and_consume_token(*binding)
        self.assertEqual(self.events, [])
