"""Existing clients keep the same tools. Reports are inert and expose no decision credentials."""

from pathlib import Path
from threading import RLock
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from iuos.app._reports import ReportArchive
from iuos.app.mcp_server import McpRouter, _VERSIONS
from iuos.domain import SemanticGraph, canonical_json


class ReportChat(TestCase):
    def setUp(self):
        graph = SemanticGraph("shop", version_tokens={"ERP": "v1"})
        r = SimpleNamespace(config=SimpleNamespace(plant_namespace="shop", max_spindle_temp_c=78),
                            reports=ReportArchive(), approval_secret="operator-key", operation_lock=RLock(),
                            coordinator=SimpleNamespace(get_ticket=Mock()), sync_snapshot=Mock(return_value=graph),
                            last_full_snapshot=graph)
        self.router = McpRouter(r)
        r.reports.failure("shop", ["O"], "BASELINE_UNAVAILABLE", baseline_plan_id="operator-key")

    def request(self, method, params, session=None):
        headers = {"MCP-Session-Id": session} if session else {}
        return self.router.handle_jsonrpc(dict(id=1, method=method, params=params, jsonrpc="2.0"), headers)

    def test_all_protocol_revisions_keep_old_diagnostics_and_read_only_report_queries(self):
        r = self.router.runtime
        for version in _VERSIONS:
            _, answer, session = self.request("initialize", dict(protocolVersion=version))
            self.assertEqual(answer["result"]["protocolVersion"], version)
            _, result, _ = self.request("tools/list", {}, session)
            self.assertEqual({row["name"] for row in result["result"]["tools"]}, {
                "iuos_snapshot", "iuos_diagnose", "iuos_plan_schedule", "iuos_verify_plan", "iuos_stage_dispatch",
                "iuos_approval_status", "iuos_audit_trace", "iuos_stage_recovery"})
            def diagnose(**args):
                return self.request("tools/call", dict(name="iuos_diagnose", arguments=args), session)[1]
            with patch("iuos.app.mcp_server.diagnostics", return_value={"capability_gaps": []}):
                old = diagnose(work_order_ids=["O"])
                self.assertEqual(old["result"]["structuredContent"], {"capability_gaps": []})
            r.sync_snapshot.reset_mock()
            reply = diagnose(reports={"order_id": "O", "limit": 1})
            self.assertNotIn("operator-key", canonical_json(reply))
            self.assertEqual(reply["result"]["structuredContent"]["reports"]["total"], 1)
            for query in ({"decide": True}, {"solve": True}, {"max_trials": 10}, {"limit": True}, {"limit": 21}):
                self.assertIn("error", diagnose(reports=query))
            for name in ("iuos_decide", "iuos_reserve", "iuos_release"):
                self.assertIn("error", self.request("tools/call", dict(name=name), session)[1])
            self.assertFalse(r.sync_snapshot.called or r.coordinator.get_ticket.called)
            self.router.end_session(session)
            self.assertEqual(self.request("tools/list", {}, session)[0], 404)

    def test_context_forbids_elevation_and_preserves_evidence_limits(self):
        root = Path(__file__).resolve().parents[2] / "dsh"
        plugin = (root / "plugins/iuos-context/index.mjs").read_text(encoding="utf-8")
        for phrase in ("iuos_diagnose", "reports", "禁止", "UNKNOWN", "INFEASIBLE", "未获证", "二次批准",
                       "补偿令牌", "回读齐全", "recovery_required", "dispatch_executable=true"):
            self.assertIn(phrase, plugin)
        self.assertNotIn("fetch(", plugin)
        self.assertNotIn("/api/", plugin)
        self.assertNotIn("child_process", plugin)
