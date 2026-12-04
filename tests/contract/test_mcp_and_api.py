"""Exercise Phase 3 over real loopback HTTP with the compiled Ring-0 DLL."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
from secrets import token_urlsafe
from shutil import rmtree
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import patch
from uuid import uuid4

from iuos.adapters import (
    ERPNextCappAdapter, ERPNextMesAdapter, ERPNextOrderAdapter, FreppleApsAdapter,
    FuxaScadaAdapter, OpenPlcAdapter,
)
from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.app.http_api import create_http_server
from iuos.domain import sha256_hex
from iuos.ring0 import RustRing0Bridge

from tests.contract.api_clients import McpApiClient
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start


_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "2026-07-28")
_TOOL_NAMES = {
    "iuos_snapshot", "iuos_diagnose", "iuos_audit_trace", "iuos_plan_schedule",
    "iuos_verify_plan", "iuos_stage_dispatch", "iuos_approval_status", "iuos_stage_recovery",
}
_SNAPSHOT_FIELDS = {"resources", "orders", "processes", "schedules", "executions", "telemetry", "control"}
_APPROVAL_HEADER = "X-IUOS-Approval-Token"
_ORDER_IDS = ["ORD-A"]
_RUNTIME_DIR = Path(__file__).resolve().parents[2] / ".tmp"


class McpAndApiTests(McpApiClient, unittest.TestCase):
    def setUp(self):
        self.enterContext(snapshots_at_shift_start())
        _RUNTIME_DIR.mkdir(exist_ok=True)
        temp = (_RUNTIME_DIR / f"mcp-api-{uuid4().hex}").resolve()
        self.assertEqual(temp.parent, _RUNTIME_DIR.resolve())
        temp.mkdir()
        self.addCleanup(rmtree, temp)
        self.static_dir = temp / "ui"
        self.static_dir.mkdir()
        (self.static_dir / "index.html").write_text("<title>IUOS</title>", encoding="utf-8")
        config = replace(load_config(_RUNTIME_DIR.parent / "iuos.toml.example"), state_dir=temp / "state")
        self.adapters = build_fake_bundle()
        ring0 = self.enterContext(RustRing0Bridge())
        self.runtime = build_runtime(config, adapters=self.adapters, ring0=ring0, approval_secret=token_urlsafe(32))
        self.addCleanup(self.runtime.close)
        self.server = self.enterContext(create_http_server(
            self.runtime, host="127.0.0.1", port=0, static_dir=self.static_dir,
        ))
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.server.shutdown)
        self.session = None
        self.request_id = 0

    def _stage_dispatch(self, *, reason="Contract dispatch"):
        plan = self._tool("iuos_plan_schedule", work_order_ids=_ORDER_IDS, horizon_min=120, objective="makespan")
        self.assertTrue(plan["feasible"])
        self.assertEqual({op["order_id"] for op in plan["operations"]}, set(_ORDER_IDS))
        cert = self._tool("iuos_verify_plan", plan_id=plan["plan_id"], include_plc_codegen=True)
        self.assertEqual(cert["smt_status"], "UNSAT")
        self.assertTrue(cert["verified"])
        self.assertTrue(cert["st_interlocks_proved"])
        self.assertEqual(cert["st_proof_model"]["inputs"], ["MachineReady", "SafetyInterlockOk", "EmergencyStopN"])
        self.assertIn("outside the proof", cert["st_proof_model"]["scope"])
        self.assertTrue(cert["structured_text"])
        ticket = self._tool("iuos_stage_dispatch", plan_id=plan["plan_id"], cert_id=cert["cert_id"], reason=reason)
        self.assertEqual(ticket["status"], "pending")
        self.assertEqual(ticket["operations"], plan["operations"])
        self.assertEqual(ticket["makespan_min"], plan["makespan_min"])
        self.assertEqual(ticket["structured_text"], cert["structured_text"])
        return ticket

    def _decide(self, approval_id, *, approved=True, token=None, status=200, note="Reviewed at cockpit"):
        headers = {_APPROVAL_HEADER: token} if token is not None else {}
        path = f"/api/v1/approvals/{approval_id}/decision"
        code, _, raw = self._request("POST", path, {
            "approved": approved, "actor": "operator-1", "decision_note": note,
        }, headers)
        self.assertEqual(code, status, raw)
        return json.loads(raw)

    def _mutations(self):
        return [event for event in self.adapters.schedule.events if not event.endswith(".read")]

    def _assert_no_writes(self):
        self.assertEqual(self._mutations(), [])
        self.assertFalse(self.adapters.schedule.records)
        self.assertFalse(self.adapters.execution.records)
        self.assertFalse(self.adapters.control.programs)

    def test_polling_publishes_the_expired_approval_to_sse_subscribers(self):
        self._initialize(_VERSIONS[-1])
        ticket = self._stage_dispatch()
        stream = self._open_events()
        with patch("iuos.engine.approval.time", return_value=ticket["expires_at_unix"]):
            code, _, raw = self._request("GET", "/api/v1/state")
            self.assertEqual(code, 200)
            resolved, = json.loads(raw)["recent_approvals"]
            self.assertEqual(resolved["status"], "expired")
            self.assertEqual(self._event(stream, "approval.resolved"), resolved)
            self.assertEqual(json.loads(self._request("GET", "/api/v1/approvals")[2]), [resolved])

    def test_health_and_live_state(self):
        code, _, raw = self._request("GET", "/api/health")
        self.assertEqual(code, 200)
        health = json.loads(raw)
        self.assertEqual(health["service"], "iuos-kernel")
        self.assertEqual(health["plant_namespace"], self.runtime.config.plant_namespace)
        self.assertTrue(health["ok"])
        self.assertTrue(health["ring0_chain_valid"])
        self.assertEqual(set(health["adapters"]), {"order", "process", "schedule", "execution", "telemetry", "control"})
        self.assertTrue(all(adapter["ready"] for adapter in health["adapters"].values()))
        code, _, raw = self._request("GET", "/api/v1/state")
        self.assertEqual(code, 200)
        state = json.loads(raw)
        self.assertTrue(_SNAPSHOT_FIELDS <= state.keys())
        self.assertEqual(set(state["orders"]), {"ORD-A", "ORD-B"})
        self.assertEqual(state["pending_approvals"], [])
        self.assertEqual(state["recent_approvals"], [])
        self.assertEqual(state["recent_audit"], [])
        self.assertIn("capability_gaps", state["diagnostics"])
        self.adapters.order.orders.pop("ORD-B")
        self.assertEqual(set(json.loads(self._request("GET", "/api/v1/state")[2])["orders"]), set(_ORDER_IDS))

    def test_mcp_protocol_and_exact_tool_surface(self):
        for version in _VERSIONS:
            with self.subTest(version=version):
                self.session = None
                result = self._initialize(version)
                self.assertEqual(result["protocolVersion"], version)
                self.assertIn("out of band", result["instructions"])
                self.assertIn("tools", result["capabilities"])
        headers, response = self._mcp("notifications/initialized", notification=True, status=202)
        self.assertEqual(headers["Mcp-Session-Id"], self.session)
        self.assertIsNone(response)
        for method, result in (("ping", {}), ("resources/list", {"resources": []}), ("prompts/list", {"prompts": []})):
            self.assertEqual(self._mcp(method)[1]["result"], result)
        headers, response = self._mcp("tools/list")
        self.assertEqual(headers["Mcp-Session-Id"], self.session)
        tools = response["result"]["tools"]
        self.assertEqual(len(tools), 8)
        self.assertEqual({tool["name"] for tool in tools}, _TOOL_NAMES)
        self.assertEqual(self._mcp("unrecognized")[1]["error"]["code"], -32601)
        self.assertEqual(self._request("GET", "/mcp")[0], 405)
        self.assertEqual(self._request("DELETE", "/mcp", headers={"Mcp-Session-Id": self.session})[0], 204)
        self.assertEqual(self._mcp("ping", status=404)[1]["error"]["message"], "Unknown session")

    def test_dispatch_commits_only_with_operator_token_and_has_verified_receipts(self):
        self._initialize(_VERSIONS[-1])
        snapshot = self._tool("iuos_snapshot", order_ids=_ORDER_IDS)
        self.assertEqual(set(snapshot["orders"]), set(_ORDER_IDS))
        self.assertTrue(_SNAPSHOT_FIELDS <= snapshot.keys())
        filtered = self._tool("iuos_snapshot", domains=["erp", "resources"], work_order_ids=_ORDER_IDS,
                              resource_ids=["M1"])
        self.assertEqual(set(filtered) & _SNAPSHOT_FIELDS, {"orders", "resources"})
        self.assertEqual(set(filtered["resources"]), {"M1"})
        self.assertEqual(self._tool("iuos_diagnose", work_order_ids=_ORDER_IDS)["capability_gaps"], [])
        ticket = self._stage_dispatch()
        approval_id = ticket["approval_id"]
        self.assertEqual(json.loads(self._request("GET", "/api/v1/approvals")[2]), [ticket])
        self.assertEqual(json.loads(self._request("GET", "/api/v1/state")[2])["pending_approvals"], [ticket])
        self._decide(approval_id, status=401)
        self._decide(approval_id, token="wrong-token", status=401)
        self._assert_no_writes()
        self.assertEqual(self._tool("iuos_approval_status", approval_id=approval_id), ticket)

        resolved = self._commit_with_progress(approval_id)
        self.assertEqual(resolved["status"], "committed")
        self.assertEqual({r["adapter"] for r in resolved["receipts"]}, {"schedule", "execution", "control"})
        self.assertTrue(self.adapters.schedule.records)
        self.assertTrue(self.adapters.execution.records)
        self.assertTrue(self.adapters.control.programs)
        self.assertEqual(self._mutations(), ["schedule.write", "execution.write", "control.write", "control.write"])
        events = self.adapters.schedule.events
        for adapter in ("schedule", "execution", "control"):
            with self.subTest(adapter=adapter):
                self.assertIn(f"{adapter}.read", events[events.index(f"{adapter}.write") + 1:])
        self.assertEqual(self._tool("iuos_approval_status", approval_id=approval_id), resolved)
        audit = self._tool("iuos_audit_trace", limit=3)
        self.assertTrue(audit["chain_valid"])
        self.assertEqual([entry["action"] for entry in audit["entries"]],
                         ["approval.staged", "approval.dispatching", "approval.committed"])
        staged, accepted, resolved = audit["entries"]
        self.assertEqual(staged["entry_hash"], accepted["prev_hash"])
        self.assertEqual(accepted["entry_hash"], resolved["prev_hash"])
        for entry in audit["entries"]:
            fields = ("seq", "timestamp", "actor", "action", "subject_id", "payload_digest", "prev_hash")
            self.assertEqual(entry["entry_hash"], sha256_hex(tuple(entry[field] for field in fields)))

    def _commit_with_progress(self, approval_id):
        stream, release = self._open_events(), Event()
        write = self.adapters.schedule.write_allocations

        def pause_write(*args):
            self.assertTrue(release.wait(5), "No SSE progress arrived while APS write was blocked")
            return write(*args)

        with (patch.object(self.adapters.schedule, "write_allocations", side_effect=pause_write),
              ThreadPoolExecutor(max_workers=1) as pool):
            decision = pool.submit(self._decide, approval_id, token=self.runtime.approval_secret)
            try:
                initial = self._event(stream, "saga.progress")
                self.assertEqual((initial["approval_id"], initial["status"]), (approval_id, "running"))
                self.assertEqual(self._event(stream, "saga.progress")["steps"][0], {
                    "step_id": "schedule", "adapter": "schedule", "status": "running", "error": None,
                })
                self.assertFalse(decision.done())
                code, _, raw = self._request("GET", "/api/v1/state")
                self.assertEqual(code, 200)
                state = json.loads(raw)
                self.assertTrue(state["snapshot_cached"])
                self.assertEqual(state["pending_approvals"], [])
                self.assertEqual(state["recent_approvals"][-1]["status"], "dispatching")
            finally:
                release.set()
            resolved = decision.result(timeout=5)
        for index in range(len(initial["steps"])):
            if index:
                self.assertEqual(self._event(stream, "saga.progress")["steps"][index]["status"], "running")
            self.assertEqual(self._event(stream, "saga.progress")["steps"][index]["status"], "committed")
        final = self._event(stream, "saga.progress")
        self.assertEqual((final["tx_id"], final["status"]), (resolved["tx_id"], "committed"))
        self.assertEqual(self._event(stream, "approval.resolved"), resolved)
        return resolved

    def test_rejection_and_sse(self):
        stream = self._open_events()
        ticket = self._stage_dispatch()
        self.assertEqual(self._event(stream, "approval.staged"), ticket)
        resolved = self._decide(ticket["approval_id"], approved=False, token=self.runtime.approval_secret)
        self.assertEqual(resolved["status"], "rejected")
        self.assertEqual(self._event(stream, "approval.resolved"), resolved)
        self._assert_no_writes()
        self._decide(ticket["approval_id"], token=self.runtime.approval_secret, status=409)
        self._assert_no_writes()

    def test_recovery_stages_event_and_waits_for_operator(self):
        self.adapters.execution.fail_write = True
        self.adapters.schedule.fail_compensation = True
        ticket = self._stage_dispatch()
        failed = self._decide(ticket["approval_id"], token=self.runtime.approval_secret)
        self.assertEqual(failed["status"], "recovery_required")
        self.assertTrue(self.adapters.schedule.records)
        self.adapters.schedule.fail_compensation = False
        before = self._mutations()
        stream = self._open_events()
        recovery = self._tool("iuos_stage_recovery", tx_id=failed["tx_id"])
        self.assertEqual(self._event(stream, "approval.staged"), recovery)
        self.assertEqual(recovery["status"], "pending")
        self.assertEqual(self._mutations(), before)
        resolved = self._decide(recovery["approval_id"], token=self.runtime.approval_secret)
        for status in ("rolling_back", "rolling_back", "rolling_back", "rolled_back"):
            progress = self._event(stream, "saga.progress")
            self.assertEqual((progress["tx_id"], progress["status"]), (recovery["tx_id"], status))
        self.assertEqual(self._event(stream, "approval.resolved"), resolved)
        self.assertEqual(resolved["status"], "rolled_back")
        self.assertFalse(self.adapters.schedule.records)

    def test_mcp_redacts_echoed_id_and_ticket_fields(self):
        secret = self.runtime.approval_secret
        self._mcp("ping", request_id=secret)
        ticket = self._stage_dispatch(reason=f"operator token {secret}")
        self._decide(ticket["approval_id"], approved=False, token=secret, note=f"note {secret}")
        self._tool("iuos_approval_status", approval_id=ticket["approval_id"])
        self.assertFalse(secret.encode() in self._request("GET", "/api/v1/approvals")[2])
        import sqlite3
        with patch.object(self.runtime.coordinator, "list_tickets", side_effect=sqlite3.OperationalError("locked")):
            self.assertEqual(self._request("GET", "/api/v1/approvals")[0], 503)

    def test_static_assets_and_local_cors(self):
        origin = "http://localhost:5173"
        code, headers, raw = self._request("GET", "/", headers={"Origin": origin})
        self.assertEqual(code, 200)
        self.assertEqual(headers.get_content_type(), "text/html")
        self.assertEqual(headers["Access-Control-Allow-Origin"], origin)
        self.assertEqual(raw, b"<title>IUOS</title>")
        code, headers, _ = self._request("OPTIONS", "/api/v1/approvals/example/decision", headers={"Origin": origin})
        self.assertEqual(code, 204)
        self.assertIn(_APPROVAL_HEADER, headers["Access-Control-Allow-Headers"])
        self.assertEqual(self._request("GET", "/%2e%2e/state/saga_wal.sqlite3")[0], 404)
        self.assertEqual(self._request("POST", "/mcp", {}, {"Origin": "https://example.org"})[0], 403)
        self.assertEqual(self._request("POST", "/api/v1/shutdown", {})[0], 401)
        code, _, raw = self._request("POST", "/api/v1/shutdown", {}, {_APPROVAL_HEADER: self.runtime.approval_secret})
        self.assertEqual((code, json.loads(raw)), (200, {"stopping": True}))
        self.assertTrue(self.server.stopping.is_set())


class NativeFactoryTests(unittest.TestCase):
    def test_builds_all_native_adapters_without_connecting(self):
        token = token_urlsafe(32)
        with (patch("socket.socket.connect", side_effect=AssertionError("Unexpected network access")),
              patch.dict(os.environ, {"IUOS_APPROVAL_TOKEN": token})):
            temp = self.enterContext(TemporaryDirectory(dir=_RUNTIME_DIR))
            runtime = build_runtime(replace(load_config(_RUNTIME_DIR.parent / "iuos.toml.example"), state_dir=Path(temp)))
        self.addCleanup(runtime.close)
        types = (ERPNextOrderAdapter, ERPNextCappAdapter, FreppleApsAdapter, ERPNextMesAdapter, FuxaScadaAdapter, OpenPlcAdapter)
        for name, cls in zip(("order", "process", "schedule", "execution", "telemetry", "control"), types, strict=True):
            with self.subTest(adapter=name):
                self.assertIsInstance(getattr(runtime.adapters, name), cls)
        self.assertIsInstance(runtime.ring0, RustRing0Bridge)
        self.assertTrue(runtime.ring0.verify_audit_chain())
        self.assertEqual(runtime.wal_store.db_path, runtime.config.state_dir / "saga_wal.sqlite3")
        self.assertEqual(runtime.approval_secret, token)
