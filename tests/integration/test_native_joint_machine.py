"""Two operator decisions on one disposable order and one software-only controller group."""

from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from deploy.bootstrap import seed_ot
from iuos.adapters._openplc_program import program_version
from iuos.domain import canonical_json
from tests.fakes.prerequisite_site import WMS, MES
from tests.integration.native_rework_site import isolated_erp
from tests.integration.prereq_dispatch_aps import scoped_schedule
from tests.integration.prereq_job_cards import empty, native_jobs, readback
from tests.integration.prerequisite_qualification import qualified
from tests.integration.test_native_machine import MachineChecks, _identity
from tests.integration import test_native_southbound_conformance as conformance
from tests.integration.twin_baseline import counts


_ENABLED = all(os.environ.get(key) == "1" for key in ("IUOS_RUN_NATIVE_MACHINE", "IUOS_RUN_ISOLATED_PREREQ_STATION"))


@skipUnless(_ENABLED, "requires both the disposable ERP and virtual controller gates")
class NativeJointMachine(MachineChecks):
    def setUp(self):
        _, _, self.baseline = self.preflight()
        self.fuxa, self.control = seed_ot._ports()
        self.assertEqual(self.project(), self.baseline)
        self.aliases = dict(zip(("BAT", "CHS", "JOIN"), self.ids, strict=True))
        self._mark_idle()
        self.site = conformance.NativeSouthboundConformance()
        self.site.connect(Path(__file__).resolve().parents[2] / "iuos.toml", "plant.default.automotive")
        self.assertFalse(any(counts(self.site).values()))
        self.addCleanup(self._check_restoration, self.site, self.site.evidence())

    def _mark_idle(self):
        first = datetime.fromisoformat(self.control.read_control()[0].observed_at)
        self.project_since = first.isoformat(timespec="seconds")

    def _bind(self, wire):
        self.assertEqual(_identity(), self.identity)
        self.assertEqual(self.project(), self.baseline)
        seed_ot._check_scada(self.fuxa, set(self.ids), False)
        for row in wire["resources"]:
            row["resource_id"] = self.aliases[row["resource_id"]]
        samples = json.loads(canonical_json(self.control.read_control()))
        self.assertCountEqual([row["resource_id"] for row in samples], self.ids)
        for sample in samples:
            self.assertEqual(sample["program_version"], self.before_version)
            self.assertEqual(sample["registers"], self.baseline[3])
            # The unchanged idle project retains its first observation time across strong reads.
            sample["observed_at"] = self.project_since
            wire["revisions"]["control:" + sample["resource_id"]] = sample["program_version"]
        wire["control"] = samples

    def _prepare(self, folder):
        with self.fixture.open(folder) as station:
            a = self.fixture.stage(include_plc_codegen=True)
            review = a["record_reconciliation"]
            self.assertTrue(review["include_plc_codegen"])
            self.assertEqual(review["plc_proof_version"], "iuos.st.bmc.v1")
            self.assertEqual([p["target"] for p in review["actions"]], [WMS, MES])
            self.assertEqual(a["status"], "pending")
            empty(self)
            accepted = station.decide(a["approval_id"], True, "operator-a")
            self.assertEqual(accepted["status"], "committed", accepted["decision_note"])
            self.assertFalse(accepted["receipts"])
            tx = self.fixture.runtime.wal_store.get_transaction(accepted["tx_id"])
            self.assertEqual([s.adapter for s in tx.steps], [WMS, MES])
            self.assertTrue(all(s.status.value == "committed" and s.receipt.after_versions for s in tx.steps))
            self.assertEqual(self.project(), self.baseline)
            empty(self)
            print("A", tx.tx_id, a["snapshot_id"], review["source_cert_id"], "SRE and binding only", flush=True)
            return a

    def _dispatch(self, station, a):
        self.assertEqual(station.review(a["approval_id"])["status"], "committed")
        b = station.stage("dispatch", approval_id=a["approval_id"])
        self.assertEqual(b["record_reconciliation"]["prerequisite"], a["approval_id"])
        for key in ("approval_id", "snapshot_id", "plan_id", "change_digest"):
            self.assertNotEqual(a[key], b[key])
        self.assertNotEqual(b["cert_id"], a["record_reconciliation"]["source_cert_id"])
        self.assertEqual(b["consistency"], "revision_checked")
        c = self.fixture.runtime.coordinator
        plan, cert = c._plans[b["plan_id"]], c._certs[b["cert_id"]]
        self.assertTrue(plan.dispatch_executable)
        self.assertFalse(plan.pending_external_actions or plan.assembly_rebindings)
        self.assertEqual((plan.snapshot_id, cert.snapshot_id), (b["snapshot_id"],)*2)
        self._check_proof(json.loads(canonical_json(cert)))
        self.assertNotEqual(self.ticket, b["approval_id"])
        self.ticket = b["approval_id"]
        self.wal = self.fixture.runtime.wal_store
        self.scope.allow(plan.operations)
        empty(self)
        self.assertEqual(_identity(), self.identity)
        self.assertEqual(self.project(), self.baseline)
        self.assertEqual(b["structured_text"], cert.structured_text)
        print("B", self.ticket, b["snapshot_id"], b["cert_id"], cert.st_sha256, flush=True)
        return plan.operations

    def _commit(self, folder, a):
        with self.fixture.open(folder) as station:
            operations = self._dispatch(station, a)
            try:
                result = station.decide(self.ticket, True, "operator-b")
                self.assertEqual(result["status"], "committed", result["decision_note"])
                self.assertEqual([r["adapter"] for r in result["receipts"]], ["schedule", "execution", "control"])
                self.check_wal(self.ticket, ("committed",)*3)
                self.assertFalse(self.wal.scan_inflight())
                self.assertTrue(self.fixture.runtime.ring0.verify_audit_chain())
                readback(self, operations)
                self._observe()
                print("Verified native dispatch", result["tx_id"], program_version(*self.approved[:2]), flush=True)
            finally:
                self.restore_plc()

    def _run(self, *, recovery):
        with (isolated_erp(with_backend=True) as (url, backend),
              scoped_schedule(self.site, aliases=self.aliases) as (scope, aps)):
            self.assertRegex(url, r"^http://127\.0\.0\.1:[0-9]+$")
            self.assertNotEqual(url, "http://127.0.0.1:38080")
            credentials = dict(self.site.credentials["erpnext"], base_url=url)
            self.scope = scope
            self.fixture = native_jobs(self, backend, credentials, aps)
            with qualified(self, self.fixture, MES), TemporaryDirectory() as folder:
                a = self._prepare(folder)
                if not recovery:
                    self._commit(folder, a)
                    return
                before, _ = self.fixture.capture()
                self._recover(folder, a)
                self._mark_idle()
                after, _ = self.fixture.capture()
                for key in ("executions", "assembly_bindings", "inventory_reservations"):
                    self.assertEqual(after[key], before[key])
                changed = {k for k, v in before["revisions"].items() if after["revisions"].get(k) != v}
                self.assertIn("execution:O", changed)
                self.assertEqual(after["revisions"]["schedule:O"], before["revisions"]["schedule:O"])
                self.assertNotEqual(after["snapshot_id"], before["snapshot_id"])
                with self.fixture.open(folder) as station:
                    with self.assertRaisesRegex(RuntimeError, "HTTP 409"):
                        station.stage("dispatch", approval_id=a["approval_id"])
                    self.assertFalse(self.fixture.runtime.wal_store.scan_inflight())
                    empty(self)
                print("Restored Job Cards advanced native revisions; refused stale claim", sorted(changed), flush=True)

    def test_approved_native_job_cards_and_machine(self):
        self._run(recovery=False)

    def test_unknown_commit_review_restore_and_reject_stale_claim(self):
        self._run(recovery=True)

    def _check_reverse(self, tx_id, review_id):
        uri = self.wal.db_path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            events = [json.loads(row[0]) for row in db.execute(
                "SELECT event_json FROM saga_journal WHERE tx_id=? ORDER BY seq", (tx_id,))]
        intents = [(r["adapter"], r["direction"], r["approval_id"]) for r in events if r["kind"] == "intent"]
        targets = ("schedule", "execution", "control")
        self.assertEqual(intents, [(t, "write", self.ticket) for t in targets]
                         + [(t, "compensate", review_id) for t in reversed(targets)])
        self.assertEqual([e["outcome"] for e in events if e["kind"] == "outcome"],
                         ["acknowledged", "acknowledged", "unknown", "restored", "restored", "restored"])

    def _lose_ack(self, folder, a):
        deploy = self.control.apply_program

        def lost(*args, **options):
            receipt = deploy(*args, **options)
            self.deployed = receipt
            raise TimeoutError("Dropped response after native OpenPLC commit")

        with self.fixture.open(folder) as station:
            operations = self._dispatch(station, a)
            with patch.object(self.control, "apply_program", side_effect=lost) as call:
                failed = station.decide(self.ticket, True, "operator-b")
            self.assertEqual(failed["status"], "recovery_required", failed["decision_note"])
            self.assertEqual(call.call_count, 1)
            tx = self.check_wal(self.ticket, ("committed", "committed", "recovery_required"))
            self.assertFalse(tx.steps[-1].receipt.after_versions)
            row, = self.wal.scan_inflight()
            self.assertEqual(row["unknown_steps"], (tx.steps[-1].step_id,))
            self._observe()
            readback(self, operations)
        with self.fixture.open(folder) as station:
            self.wal = self.fixture.runtime.wal_store
            with self.assertRaises(RuntimeError):
                station.stage("recover", tx_id=tx.tx_id)
            review = station.stage("recover", tx_id=tx.tx_id, reconcile_control=True)
            self.assertNotIn(review["approval_id"], (self.ticket, a["approval_id"]))
            preview, = review["control_reconciliation"].values()
            self.assertEqual((preview["observed"], preview["restore"], preview["runtime"], preview["resume"]),
                             (program_version(*self.approved[:2]), self.before_version, "RUNNING", True))
            self.assertEqual(_identity(), self.identity)
            self._observe()
            readback(self, operations)
            outcome = station.decide(review["approval_id"], True, "recovery-operator")
            self.assertEqual(outcome["status"], "rolled_back", outcome["decision_note"])
            self.check_wal(self.ticket, ("rolled_back",)*3)
            self._check_reverse(tx.tx_id, review["approval_id"])
            self.assertFalse(self.wal.scan_inflight())
            self.assertTrue(self.fixture.runtime.ring0.verify_audit_chain())
            self.assertEqual(self.project(), self.baseline)
            self.assertEqual(seed_ot.check_points(*self.independent, restoring=True), self.before_version)
            empty(self)
            alert, = station.alerts()
            self.assertEqual(alert["approval_id"], a["approval_id"])
            self.assertEqual(alert["action"], "retain_and_alert")
            print("Reviewed unknown PLC commit", tx.tx_id, review["approval_id"], "restored B, retained A", flush=True)

    def _recover(self, folder, a):
        self.deployed = None
        try:
            self._lose_ack(folder, a)
        finally:
            # A failed assertion must not strand the known test image. Never overwrite external drift.
            if self.deployed is not None and self.project() != self.baseline:
                self.assertEqual(_identity(), self.identity)
                self.assertEqual(self.project(), self.approved)
                self.assertEqual(dict(self.deployed.before_versions), dict.fromkeys(self.ids, self.before_version))
                self.control.compensate(self.deployed)
                self.assertEqual(self.project(), self.baseline)
                self.assertEqual(seed_ot.check_points(*self.independent, restoring=True), self.before_version)

