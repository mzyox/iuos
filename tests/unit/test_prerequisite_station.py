"""Exercise the operator's independent loopback client against the actual HTTP handler."""
from dataclasses import replace
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import Mock
import json
import os

from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.app.http_api import create_http_server
from scripts.operator_station import Station
from tests.fakes.industrial import build_fake_bundle


class OperatorStationTests(TestCase):
    def setUp(self):
        config = load_config("iuos.toml.example")
        root = self.enterContext(TemporaryDirectory())
        config = replace(config, state_dir=Path(root), ring0_dll=Path(os.getenv("IUOS_RING0_DLL", config.ring0_dll)))
        self.secret = token_urlsafe(32)
        self.runtime = build_runtime(config, adapters=build_fake_bundle(), approval_secret=self.secret)
        self.addCleanup(self.runtime.close)
        self.server = create_http_server(self.runtime, host="127.0.0.1", port=0)
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.station = Station(self.server.server_port, self.secret)
        self.request = dict(plan_id="plan", cert_id="cert", owner="shift", retain_until_unix=2000000000)

    def test_station_refuses_missing_authority_unknown_policy_and_uninstalled_ports(self):
        with self.assertRaisesRegex(RuntimeError, "401"):
            Station(self.server.server_port, "incorrect").stage("prepare", **self.request)
        with self.assertRaisesRegex(RuntimeError, "409"):
            self.station.stage("prepare", **self.request)
        for fields in [dict(**self.request, actor="user"), dict(self.request, owner=self.secret),
                       dict(self.request, retain_until_unix=True)]:
            with self.assertRaisesRegex(RuntimeError, "400"):
                self.station.stage("prepare", **fields)
        self.assertFalse(self.runtime.coordinator.list_tickets())
        self.assertEqual(self.station.alerts(), [])
        path = self.runtime.config.state_dir / "config.toml"
        path.write_text('[runtime]\napproval_policy = "ed25519"')
        with self.assertRaisesRegex(ValueError, "policy"):
            load_config(path)

    def test_two_separate_requests_review_and_explicit_decision(self):
        c = self.runtime.coordinator
        c.prerequisites = service = Mock()
        def staged(*args, **kwargs):
            return c._stage("plan", "prerequisite-1", "digest", "test", 90)
        service.stage.side_effect = staged
        t = self.station.stage("prepare", **self.request)
        service.stage_dispatch.assert_not_called()
        self.assertNotIn(self.secret, json.dumps(t))
        self.assertEqual(self.station.review(t["approval_id"])["change_digest"], "digest")
        self.assertEqual(self.station.decide(t["approval_id"], False, "lead")["status"], "rejected")
        service.approve.assert_not_called()
        service.stage_dispatch.side_effect = ValueError("missing receipt")
        with self.assertRaisesRegex(RuntimeError, "409"):
            self.station.stage("dispatch", approval_id=t["approval_id"])
        service.stage_dispatch.assert_called_once()

    def test_hmac_station_rejects_unverified_signature_without_consuming_ticket(self):
        ticket = self.runtime.coordinator._stage("plan", "prerequisite-1", "digest", "test", 90)
        path = f"approvals/{ticket.approval_id}/decision"
        for extra in ({"signature": "unverified"}, {"kid": "unknown"}, {"approval_policy": "ed25519"}):
            with self.subTest(extra=extra):
                with self.assertRaisesRegex(RuntimeError, "400"):
                    self.station._call(path, dict(approved=False, actor="lead", **extra))
                self.assertEqual(self.station.review(ticket.approval_id)["status"], "pending")
        self.assertEqual(self.station.decide(ticket.approval_id, False, "lead")["status"], "rejected")
