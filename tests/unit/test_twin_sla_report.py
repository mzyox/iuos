"""A green T4 certificate requires fresh passing measurements from both plants."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from scripts import twin_sla_report


class TwinSlaReportTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        measured = {"p95_ms": 2, "samples": 20}
        self.scale = dict(verification_id="current", primary_units=1000, resources=200, events=1200,
                          events_per_second=150, duplicate_postings=0, live=measured, replay=measured,
                          sse=measured, sse_samples=1200, replay_samples=20, live_samples=20)
        self.plant = dict(verification_id="current", uncached_state_s=1, live=measured, replay=measured,
                          what_if_s=2, what_if_commits=0, duplicate_postings=0, unauthorized_production_writes=0,
                          residual_business_records=0, audit_chain_valid=True, before_native_sha256={"ERP": "a"*64},
                          restored_native_sha256={"ERP": "a"*64})

    def generate(self, **changes):
        def record(file, payload):
            path = self.root / ".tmp" / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload), encoding="utf-8")
        record("t2/scale.json", self.scale)
        for name in ("automotive", "discrete"):
            plant = "plant.default." + name
            row = {**self.plant, "plant_namespace": plant}
            record("t4/" + plant + ".json", {**row, **(changes if name == "discrete" else {})})
        result = twin_sla_report.write_report(self.root, "current")
        self.assertEqual(result, json.loads((self.root / ".tmp/t4/sla_report.json").read_text(encoding="utf-8")))
        return result["all_slas_passed"]

    def test_mixed_runs_cannot_certify_current_gate(self):
        self.assertTrue(self.generate())
        self.assertFalse(self.generate(verification_id="older"))
        self.scale["verification_id"] = "older"
        self.assertFalse(self.generate())

    def test_failure_on_either_plant_or_at_scale_is_preserved(self):
        self.assertFalse(self.generate(uncached_state_s=2))
        self.assertFalse(self.generate(what_if_commits=1))
        self.assertFalse(self.generate(restored_native_sha256={"ERP": "b"*64}))
        self.assertFalse(self.generate(residual_business_records=1))
        self.scale["sse"] = {"p95_ms": 500}
        self.assertFalse(self.generate())

    def test_regular_scale_run_does_not_replace_pending_switched_measurement(self):
        self.assertTrue(self.generate())
        twin_sla_report.record_scale(self.root, self.scale)
        twin_sla_report.record_scale(self.root, dict(self.scale, verification_id=None))
        self.assertTrue(twin_sla_report.write_report(self.root, "current")["all_slas_passed"])
        self.assertFalse(twin_sla_report.write_report(self.root, "other")["all_slas_passed"])
