"""Exercise operator transitions through HTTP, durable Ring-0 and live port reads."""

from dataclasses import replace
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from urllib.parse import quote

from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.app.http_api import create_http_server
from iuos.domain import ExecutionRecord
from tests.fakes.industrial import build_fake_bundle


ROOT = Path(__file__).resolve().parents[2]
START = "2026-12-02T08:00:00+08:00"
END = "2026-12-02T08:10:00+08:00"


class ExecutionApiTests(TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory(dir=ROOT / ".tmp"))
        self.config = replace(load_config(ROOT / "iuos.toml.example"), state_dir=Path(temp))
        records = [ExecutionRecord("card/" + order + op, order, op, "scheduled", resource_id=rid)
                   for order in ("ORD-A", "ORD-B") for op, rid in (("cut", "M1"), ("inspect", "M3"))]
        self.ports = build_fake_bundle(executions=records)
        self.runtime = build_runtime(self.config, adapters=self.ports)
        self.addCleanup(self.runtime.close)
        self.server = self.enterContext(create_http_server(self.runtime, host="127.0.0.1", port=0))
        worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 5)
        self.addCleanup(self.server.shutdown)

    def perform(self, order, op, action, *, token=True, at=START, **extra):
        key = quote("card/" + order + op, safe="")
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        headers = {"X-IUOS-Approval-Token": self.runtime.approval_secret} if token else {}
        try:
            body = json.dumps(dict(action=action, actor="operator", occurred_at=at, **extra))
            conn.request("POST", f"/api/v1/executions/{key}/transition", body, headers)
            with conn.getresponse() as result:
                return result.status, json.load(result)
        finally:
            conn.close()

    def test_legacy_workstation_route_cannot_post_actuals(self):
        original = dict(self.ports.execution.records)
        for token in (False, True):
            self.assertEqual(self.perform("ORD-A", "cut", "start", token=token)[0], 404)
        self.assertEqual(original, self.ports.execution.records)
        self.assertFalse(self.runtime.ring0.list_audit())

    def test_pre_migration_receipt_is_reconciled_by_readback_on_restart(self):
        key = "card/ORD-Acut"
        before = self.ports.execution.records[key]
        after = self.ports.execution.transition_execution(key, "start", occurred_at=START)
        self.runtime.coordinator.history.begin_execution("operator", "execution.started", before, after)
        self.runtime.close()
        resumed = build_runtime(self.config, adapters=self.ports)
        self.addCleanup(resumed.close)
        self.assertEqual([e.action for e in resumed.ring0.list_audit()], ["execution.started"])
        self.assertTrue(resumed.ring0.verify_audit_chain())
