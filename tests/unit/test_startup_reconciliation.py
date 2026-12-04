"""Startup only inspects durable facts. It does not contact a write port."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.domain import SagaStatus, SagaTransaction, SagaStepRecord, canonical_json
from iuos.engine import solve_schedule, verify_plan
from iuos.ring0 import Ring0Error, RustRing0Bridge
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start


class StartupReconciliation(TestCase):
    def setUp(self):
        self.enterContext(snapshots_at_shift_start())
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.config = replace(load_config(Path("iuos.toml.example")), state_dir=self.folder)
        self.adapters = build_fake_bundle()

    def boot(self):
        bridge = self.enterContext(RustRing0Bridge())
        runtime = build_runtime(self.config, adapters=self.adapters, ring0=bridge)
        self.addCleanup(runtime.close)
        return runtime

    def proposal(self, app):
        graph = app.sync_snapshot()
        coordinator = app.coordinator
        plan = coordinator.register_plan(solve_schedule(graph, ["ORD-A"]))
        cert = coordinator.register_cert(verify_plan(plan, graph))
        return plan, cert

    def test_tail_cut_cannot_pass_a_valid_shorter_chain(self):
        app = self.boot()
        p, c = self.proposal(app)
        ticket = app.coordinator.stage_dispatch(p.plan_id, c.cert_id)
        app.coordinator.decide(ticket.approval_id, False, "planner")
        db = app.wal_store.db_path
        app.close()
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DELETE FROM approval_events WHERE seq=(SELECT MAX(seq) FROM approval_events)")
        with self.assertRaises((ValueError, Ring0Error, RuntimeError)):
            self.boot()

    def test_missing_seal_cannot_be_migrated_as_legacy(self):
        app = self.boot()
        db = app.wal_store.db_path
        app.close()
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DROP TABLE ring0_state")
        with self.assertRaises((ValueError, Ring0Error, RuntimeError)):
            self.boot()

    def test_orphan_quarantines_only_its_resources_without_mutating_remote_state(self):
        app = self.boot()
        plan, _ = self.proposal(app)
        resources = sorted({r for op in plan.operations for r in op.resource_ids})
        step = SagaStepRecord("schedule", "schedule", status=SagaStatus.RUNNING)
        tx = SagaTransaction("orphan", "no-ticket", status=SagaStatus.RUNNING, steps=(step,))
        app.wal_store.create(tx, resources)
        app.close()
        after = self.boot()
        scan, = after.coordinator.startup_reconciliation
        self.assertTrue(scan["orphan"])
        self.assertNotIn("receipt", canonical_json(scan))
        self.assertEqual(after.wal_store.get_transaction(tx.tx_id), tx)
        p, c = self.proposal(after)
        with self.assertRaisesRegex(ValueError, "reconciliation"):
            after.coordinator.stage_dispatch(p.plan_id, c.cert_id)
