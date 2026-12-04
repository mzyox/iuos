"""An approved shift can be replanned after physical execution and a late receipt."""

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.app.mcp_server import McpRouter
from tests.fakes.industrial import build_fake_bundle


ROOT = Path(__file__).resolve().parents[2]


class RollingDispatchTest(TestCase):
    def setUp(self):
        scene = json.loads((ROOT / "deploy/scenarios/automotive_shift.json").read_text(encoding="utf-8"))
        example = load_config(ROOT / "iuos.toml.example")
        pure_planning = {key: value for key, value in example.raw_config.items() if key not in ("fuxa", "openplc")}
        config = replace(example, raw_config=pure_planning,
                         state_dir=Path(self.enterContext(TemporaryDirectory(dir=ROOT / ".tmp"))),
                         plant_namespace=scene["plant_namespace"], planning_model="automotive-sequence")
        aps = {key: scene[key] for key in ("lines", "setup")}
        self.erp = {key: value for key, value in scene.items() if key not in aps}
        self.enterContext(patch("iuos.adapters.shift_snapshot.read_shift_erp", return_value=self.erp))
        self.enterContext(patch("iuos.adapters.shift_snapshot.read_shift_frepple", return_value=aps))
        self.ports = build_fake_bundle()
        self.ports.execution.tracks_window = True
        self.runtime = build_runtime(config, adapters=self.ports)
        self.addCleanup(self.runtime.close)
        self.mcp = McpRouter(self.runtime)

    def call(self, tool, **kwargs):
        reply = self.mcp._request("tools/call", {"name": tool, "arguments": kwargs})
        self.assertFalse(reply.get("isError"), reply)
        return reply["structuredContent"]

    def dispatch(self, **options):
        plan = self.call("iuos_plan_schedule", **options)
        proof = self.call("iuos_verify_plan", plan_id=plan["plan_id"])
        self.assertEqual((proof["smt_status"], proof["ok"]), ("UNSAT", True), proof)
        staged = self.call("iuos_stage_dispatch", plan_id=plan["plan_id"], cert_id=proof["cert_id"])
        self.assertEqual(self.runtime.coordinator.decide(staged["approval_id"], True, "operator").status, "committed")
        return proof

    def test_locked_prefix_survives_second_approval_and_only_free_work_tracks_late_receipt(self):
        baseline = self.dispatch()
        original = dict(self.ports.execution.records)
        bookings = dict(self.ports.schedule.records)
        self.assertEqual(len(original), 48)
        earliest_end = min(row.ends_at for row in original.values())
        events = sorted((time, priority, action, row.execution_id) for row in original.values()
                        for time, priority, action in ((row.starts_at, 1, "start"), (row.ends_at, 0, "complete"))
                        if time <= earliest_end)
        for time, _, action, record_id in events:
            self.ports.execution.transition_execution(record_id, action, occurred_at=time)
        self.assertIsNone(self.call("iuos_snapshot")["planning"]["candidate_plan"])
        locked = {key: row for key, row in self.ports.execution.records.items() if row.assignment_locked()}
        self.assertEqual({r.state for r in locked.values()}, {"running", "completed"})
        self.erp["materials"] = deepcopy(self.erp["materials"])
        self.erp["materials"]["supplies"][-1].update(available_at="08:41:00", available_s=2460)
        drift = self.call("iuos_diagnose")["process_version_drift"]
        self.assertEqual({r["operation_id"] for r in drift},
                         {r.operation_id for key, r in original.items() if key not in locked})
        proof = self.dispatch(as_of=earliest_end)
        updated = self.ports.execution.records
        self.assertEqual(original.keys(), updated.keys())
        self.assertEqual(locked, {key: updated[key] for key in locked})
        fixed_ids = {row.operation_id for row in locked.values()}
        self.assertEqual(bookings.keys(), self.ports.schedule.records.keys())
        for key, row in bookings.items():
            if row.operation_id in fixed_ids:
                self.assertEqual(row, self.ports.schedule.records[key])
        self.assertTrue(any(r.starts_at != original[key].starts_at for key, r in updated.items()))
        ledger = proof["materials"]["PACK-STD"]
        self.assertEqual((ledger["total_consumed"], ledger["min_balance"]), (5, 0))
        self.assertEqual(next(e["time_s"] for e in ledger["events"] if e["id"] == "MAT-ASN-01"), 2460)
        def starts_before_receipt(events):
            return [e["id"] for e in events if e["kind"] == "consumption" and e["time_s"] < 2460]
        self.assertGreater(len(starts_before_receipt(baseline["materials"]["PACK-STD"]["events"])), 2)
        self.assertLessEqual(len(starts_before_receipt(ledger["events"])), 2)
        self.assertFalse(self.call("iuos_diagnose")["process_version_drift"])
        self.assertTrue(self.runtime.ring0.verify_audit_chain())
