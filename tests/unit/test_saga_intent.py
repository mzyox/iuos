"""Crash-window and durable intent tests. Only local fake ports and real SQLite are used."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from iuos.domain import SagaStatus, SagaStepRecord, SagaTransaction, canonical_json
from iuos.engine import SagaWalStore, solve_schedule, sync_semantic_graph, verify_plan
from iuos.engine.saga import execute_saga, recover_saga
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start


class IntentTests(TestCase):
    def setUp(self):
        self.enterContext(snapshots_at_shift_start())
        self.db = Path(self.enterContext(TemporaryDirectory())) / "wal.db"
        self.wal = SagaWalStore(self.db)
        self.ports = build_fake_bundle()
        self.graph = sync_semantic_graph("plant", self.ports)
        self.plan = solve_schedule(self.graph, ["ORD-A"])
        self.cert = verify_plan(self.plan, self.graph)
        self.ports.schedule.events.clear()

    def execute(self):
        return execute_saga("saga", "original", self.plan, self.cert, self.graph, self.ports, self.wal)

    def test_timeout_after_remote_commit_keeps_the_whole_saga_for_reconciliation(self):
        port = self.ports.execution
        write = port.write_executions

        def response_lost(*args):
            report, = SagaWalStore(self.db).scan_inflight()
            self.assertEqual(tuple(report["unknown_steps"]), ("execution",))
            write(*args)
            raise TimeoutError("remote ambiguity private-message")

        with patch.object(port, "write_executions", side_effect=response_lost):
            result = self.execute()
        self.assertEqual(result.status, SagaStatus.RECOVERY_REQUIRED)
        self.assertTrue(self.ports.schedule.records)
        self.assertTrue(port.records)
        restarted = SagaWalStore(self.db)
        report, = restarted.scan_inflight()
        self.assertEqual(tuple(report["unknown_steps"]), ("execution",))
        self.assertNotIn("private-message", canonical_json(report))
        self.assertNotIn('"idempotency_key"', canonical_json(report))
        self.assertNotIn("compensation", canonical_json(report))
        before = list(port.events)
        with self.assertRaisesRegex(ValueError, "unknown"):
            recover_saga(result, self.ports, restarted)
        self.assertEqual(before, port.events)

    def test_crash_during_inverse_is_not_replayed(self):
        self.ports.execution.fail_write = True
        port = self.ports.schedule
        real = port.compensate

        def crash(receipt):
            report, = SagaWalStore(self.db).scan_inflight()
            step = report["steps"][0]
            self.assertEqual(step["direction"], "compensate")
            self.assertTrue(step["payload_digest"])
            self.assertTrue(step["idempotency_digest"])
            real(receipt)
            raise SystemExit("lost inverse response")

        with patch.object(port, "compensate", side_effect=crash), self.assertRaises(SystemExit):
            self.execute()
        self.assertFalse(port.records)
        restarted = SagaWalStore(self.db)
        self.assertEqual(tuple(restarted.scan_inflight()[0]["unknown_steps"]), ("schedule",))
        with self.assertRaisesRegex(ValueError, "unknown"):
            recover_saga(restarted.get_transaction("saga"), self.ports, restarted)

    def test_missing_intent_durability_stops_before_external_effect(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("""CREATE TRIGGER disk_full BEFORE INSERT ON saga_journal
                         WHEN json_extract(NEW.event_json,'$.kind')='intent'
                         BEGIN SELECT RAISE(ABORT,'disk full'); END""")
        with self.assertRaises(sqlite3.DatabaseError):
            self.execute()
        self.assertFalse(self.ports.schedule.records)
        self.assertFalse(self.ports.execution.records)

    def test_retained_receipt_and_hash_mismatch_fail_closed(self):
        tx = self.execute()
        self.assertEqual(tx.status, SagaStatus.COMMITTED)
        self.assertFalse(self.wal.scan_inflight())
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE saga_journal SET event_json='{}' WHERE seq=2")
        with self.assertRaises(ValueError):
            self.wal.scan_inflight()

    def test_stale_cas_and_inflight_scan_are_consistent(self):
        step = SagaStepRecord("schedule", "schedule")
        tx = SagaTransaction("a", "approval", steps=(step,))
        self.wal.create(tx, ("M1",))
        second = SagaWalStore(self.db)
        self.wal.update(replace(tx, status=SagaStatus.RUNNING), previous=tx)
        with self.assertRaisesRegex(ValueError, "changed"):
            second.update(replace(tx, status=SagaStatus.ROLLED_BACK), previous=tx)
        self.assertEqual(second.scan_inflight()[0]["status"], "running")

    def test_keyed_readback_requires_matching_digest_and_never_issues_an_external_write(self):
        port = self.ports.schedule
        saved = []
        write = port.write_allocations

        def lose_reply(*args):
            saved.append(write(*args))
            raise TimeoutError("transport closed")

        with patch.object(port, "write_allocations", side_effect=lose_reply):
            self.execute()
        before = list(port.events)
        wal = SagaWalStore(self.db)
        step = wal.scan_inflight()[0]["steps"][0]
        self.assertEqual(step["outcome"], "unknown")

        def lookup(key):
            return dict(idempotency_key=key, direction="write", payload_digest=step["payload_digest"], receipt=saved[0])

        for wrong in (dict(direction="compensate"), dict(payload_digest="x"), dict(idempotency_key="wrong"),
                      dict(receipt=replace(saved[0], after_versions={}))):
            with self.subTest(wrong=list(wrong)), self.assertRaises(ValueError):
                wal.reconcile_intent("saga", "schedule", lambda k: dict(lookup(k), **wrong), approval_id="read")
        tx = wal.reconcile_intent("saga", "schedule", lookup, approval_id="read")
        self.assertEqual(port.events, before)
        self.assertTrue(port.records)
        self.assertEqual(tx.status, SagaStatus.RECOVERY_REQUIRED)
        self.assertFalse(wal.scan_inflight()[0]["unknown_steps"])
        with self.assertRaises(ValueError):
            wal.reconcile_intent("saga", "schedule", lookup, approval_id="again")
        result = recover_saga(tx, self.ports, wal, recovery_approval_id="approved-rollback")
        self.assertEqual(result.status, SagaStatus.ROLLED_BACK)
        self.assertFalse(port.records)

    def test_lost_receipt_fsync_never_enters_the_rollback_path(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("""CREATE TRIGGER fsync_failed BEFORE INSERT ON saga_journal
                         WHEN json_extract(NEW.event_json,'$.outcome')='acknowledged'
                         BEGIN SELECT RAISE(ABORT,'fsync failure'); END""")
        with self.assertRaises(sqlite3.DatabaseError):
            self.execute()
        self.assertTrue(self.ports.schedule.records)
        self.assertFalse(self.ports.execution.records)
        self.assertEqual(self.wal.scan_inflight()[0]["unknown_steps"], ("schedule",))

    def test_legacy_adoption_all_rows_and_integrity_after_reopen(self):
        old = self.db.with_name("historical.db")
        with closing(sqlite3.connect(old)) as db, db:
            db.execute("CREATE TABLE saga_transactions(tx_id TEXT PRIMARY KEY,resource_ids TEXT,transaction_json TEXT)")
            for tx_id in ("z", "a", "old"):
                status = SagaStatus.ROLLED_BACK if tx_id == "old" else SagaStatus.RUNNING
                tx = SagaTransaction(tx_id, "prior", status=status)
                db.execute("INSERT INTO saga_transactions VALUES(?,?,?)", (tx_id, '["M1"]', canonical_json(tx)))
        rows = SagaWalStore(old).scan_inflight()
        self.assertEqual([r["tx_id"] for r in rows], ["a", "z"])
        self.assertEqual(rows, SagaWalStore(old).scan_inflight())
        with closing(sqlite3.connect(old)) as db, db:
            db.execute("DELETE FROM saga_journal WHERE seq=(SELECT max(seq) FROM saga_journal)")
        with self.assertRaises(ValueError):
            SagaWalStore(old)

    def test_prepared_is_not_a_commit_receipt_and_only_an_explicit_review_allows_recovery(self):
        from tests.unit.test_audit_bug_fixes import _make_frepple
        records = {}
        adapter, _ = _make_frepple(records)
        adapter.read_resources = self.ports.schedule.read_resources
        self.ports = replace(self.ports, schedule=adapter)
        self.graph = sync_semantic_graph("plant", self.ports)
        self.plan = solve_schedule(self.graph, ["ORD-A"])
        self.cert = verify_plan(self.plan, self.graph)
        write = adapter.write_allocations

        def kill(*args):
            write(*args)
            raise SystemExit("committed without response")

        with patch.object(adapter, "write_allocations", side_effect=kill), self.assertRaises(SystemExit):
            self.execute()
        wal = SagaWalStore(self.db)
        tx = wal.get_transaction("saga")
        self.assertTrue(records)
        with self.assertRaisesRegex(ValueError, "unknown"):
            recover_saga(tx, self.ports, wal)
        review = {"schedule": adapter.recovery_preview(tx.steps[0].receipt)}
        wal.assert_reconciled("saga", reviewed_steps=review)
        self.assertEqual(wal.scan_inflight()[0]["unknown_steps"], ("schedule",))
        result = recover_saga(tx, self.ports, wal, recovery_approval_id="new", reviewed_steps=review)
        self.assertEqual(result.status, SagaStatus.ROLLED_BACK)
        self.assertFalse(records)

    def test_concurrent_sqlite_writers_have_only_one_successful_transition(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        initial = SagaTransaction("shared", "approval")
        self.wal.create(initial, ("M1",))
        writers = [SagaWalStore(self.db), SagaWalStore(self.db)]
        barrier = Barrier(2)

        def change(index):
            status = (SagaStatus.RUNNING, SagaStatus.ROLLED_BACK)[index]
            barrier.wait(timeout=10)
            try:
                writers[index].update(replace(initial, status=status), previous=initial)
                return status
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            changed = [status for status in pool.map(change, range(2)) if status]
        self.assertEqual(changed, [self.wal.get_transaction("shared").status])

    def test_orphaned_storage_marker_cannot_be_refreshed_as_a_legacy_database(self):
        self.execute()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DROP TABLE saga_journal")
            db.execute("DROP TABLE saga_head")
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            SagaWalStore(self.db)

    def test_only_the_journal_contains_before_image_and_approval_binding(self):
        import json
        self.execute()
        with closing(sqlite3.connect(self.db)) as db:
            events = [json.loads(row[0]) for row in db.execute("SELECT event_json FROM saga_journal ORDER BY seq")]
        self.assertEqual(events[0]["binding"]["plan_id"], self.plan.plan_id)
        self.assertEqual(events[0]["binding"]["cert_id"], self.cert.cert_id)
        intents = [e for e in events if e["kind"] == "intent"]
        self.assertEqual([r["adapter"] for r in intents], ["schedule", "execution"])
        self.assertEqual(len(set(r["idempotency_key"] for r in intents)), 2)
        for row in intents:
            self.assertEqual(row["approval_id"], "original")
            self.assertIn("before_image", row)
            self.assertTrue(row["payload_digest"])
            self.assertTrue(row["expected_versions"])

    def test_full_scan_detects_resource_scope_tamper_even_after_terminal_commit(self):
        self.execute()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE saga_transactions SET resource_ids='[]'")
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.wal.scan_inflight()
