"""Exercise the desktop API and bridge against an in-memory SDK peer."""

from dataclasses import replace
import json
import os
from queue import Queue
from shutil import rmtree
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.app.dsh_bridge import DshSdkBridge
from iuos.app.dsh_transport import dsh_command
from iuos.app.events import EventBus
from iuos.app.http_api import create_http_server
from iuos.ring0 import RustRing0Bridge

from tests.contract.api_clients import AGENT_KEY, OPERATOR_TOKEN, ROOT, DshApiClient
from tests.fakes.dsh_sdk import FakeDshProcess
from tests.fakes.industrial import build_fake_bundle


CONFIG = "/api/v1/agent/config"
SESSIONS = "/api/v1/agent/sessions"


class DshBridgeApiTests(DshApiClient, TestCase):
    def setUp(self):
        directory = (ROOT / ".tmp").resolve()
        directory.mkdir(exist_ok=True)
        self.state = (directory / f"dsh-api-{uuid4().hex}").resolve()
        self.assertEqual(self.state.parent, directory)
        self.state.mkdir()
        self.addCleanup(rmtree, self.state)
        self.enterContext(patch.dict(os.environ, {
            "DEEPSEEK_API_KEY": "", "IUOS_LLM_API_KEY": "", "IUOS_APPROVAL_TOKEN": OPERATOR_TOKEN,
        }))
        self.enterContext(patch("iuos.app.dsh_bridge.dsh_command", return_value=["fake-dsh"]))
        config = load_config(ROOT / "iuos.toml.example")
        raw = dict(config.raw_config)
        raw["erpnext"] = {
            "base_url": "https://operator:erp-login-password@127.0.0.1:18080/path-secret?key=query-secret",
            "api_key": "erp-config-secret", "api_key_env": "ERP_KEY_ENV",
        }
        config = replace(config, state_dir=self.state, raw_config=raw)
        ring0 = self.enterContext(RustRing0Bridge())
        self.runtime = build_runtime(config, adapters=build_fake_bundle(), ring0=ring0)
        self.addCleanup(self.runtime.close)
        self.processes = Queue()
        self.runtime.dsh_bridge.close()
        self.runtime.dsh_bridge = self.make_bridge()
        self.server = self.enterContext(create_http_server(self.runtime, host="127.0.0.1", port=0))
        server_thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        server_thread.start()
        self.addCleanup(server_thread.join, 5)
        self.addCleanup(self.server.shutdown)

    def make_bridge(self):
        return DshSdkBridge(self.state, ROOT, self.runtime.events, lambda: "http://127.0.0.1:1/mcp",
                            process_factory=self._spawn)

    def _spawn(self, command, **options):
        process = FakeDshProcess(command, **options)
        self.processes.put(process)
        return process

    def _chat(self):
        session = self._request("POST", SESSIONS, {"title": "设备状态"}, status=201)
        return session["id"], f"{SESSIONS}/{session['id']}/messages"

    def test_catalog_and_config_expose_only_public_metadata(self):
        updated = self._request("POST", CONFIG, {"api_key": AGENT_KEY})
        public = self._request("GET", CONFIG, authorized=False)
        self.assertEqual(updated, public)
        self.assertTrue(public["has_api_key"])
        self.assertTrue(public["dsh_available"])
        self.assertFalse(public["dsh_running"])
        self.assertTrue(public["api_key_masked"])
        self.assertNotIn("api_key", public)
        catalog = self._request("GET", "/api/v1/catalog", authorized=False)
        self.assertEqual(catalog["workspace_root"], str(ROOT))
        self.assertEqual(catalog["plant_namespace"], self.runtime.config.plant_namespace)
        self.assertEqual({tool["name"] for tool in catalog["tools"]}, {
            "iuos_snapshot", "iuos_diagnose", "iuos_audit_trace", "iuos_plan_schedule",
            "iuos_verify_plan", "iuos_stage_dispatch", "iuos_approval_status", "iuos_stage_recovery",
        })
        for skill in catalog["skills"]:
            self.assertTrue(skill["description"])
            self.assertTrue((ROOT / skill["path"]).is_file())
        self.assertEqual({skill["name"] for skill in catalog["skills"]},
                         {"fault-recovery", "shift-scheduling", "process-kitting-scheduling"})
        endpoints = {adapter["code"]: adapter["endpoint"] for adapter in catalog["adapters"]}
        self.assertEqual({adapter["code"]: adapter["name"] for adapter in catalog["adapters"]}, {
            "ERP": "生产订单", "CAPP": "工艺路线", "APS": "高级排程", "MES": "生产执行", "SCADA": "设备遥测", "PLC": "设备控制",
        })
        self.assertEqual(set(endpoints), {"ERP", "CAPP", "APS", "MES", "SCADA", "PLC"})
        self.assertEqual(endpoints["ERP"], "https://127.0.0.1:18080")
        self.assertIn("modbus://", endpoints["PLC"])
        for secret in ("erp-config-secret", "erp-login-password", "path-secret", "query-secret", "ERP_KEY_ENV"):
            self.assertNotIn(secret, json.dumps(catalog))

    def test_operator_authentication_and_bad_requests(self):
        for method, route, body in (
            ("POST", CONFIG, {}),
            ("POST", SESSIONS, {}),
            ("DELETE", f"{SESSIONS}/unknown", None),
            ("POST", f"{SESSIONS}/unknown/messages", {"text": "Hello"}),
        ):
            with self.subTest(method=method, route=route):
                self._request(method, route, body, authorized=False, status=401)
        self.assertEqual(self._request("GET", SESSIONS, authorized=False), [])
        session_id, messages = self._chat()
        self._request("POST", messages, {"text": " "}, status=400)
        self._request("POST", messages, {"text": OPERATOR_TOKEN}, status=400)
        error = self._request("POST", messages, {"text": "Hello"}, status=503)
        self.assertIn("请先在模型设置中填写 API 密钥", error["error"])
        self._request("POST", f"{SESSIONS}/unknown/messages", {"text": "Hello"}, status=404)
        self._request("DELETE", f"{SESSIONS}/{session_id}", status=204)
        self._request("DELETE", f"{SESSIONS}/{session_id}", status=404)

    def test_prompt_tool_and_assistant_lifecycle_over_sse(self):
        self._request("POST", CONFIG, {"api_key": AGENT_KEY})
        session_id, messages = self._chat()
        stream = self._event_stream()
        text = "检查设备状态"
        accepted = self._request("POST", messages, {"text": text}, status=202)
        self.assertEqual(accepted["status"], "running")
        self.assertEqual(accepted["messages"][0]["content"], text)
        self.assertTrue(accepted["messages"][1]["streaming"])
        self.assertEqual(self._event(stream, session_id), accepted)
        self._request("POST", messages, {"text": "Second prompt"}, status=400)
        self._request("DELETE", f"{SESSIONS}/{session_id}", status=400)
        process = self._start_process()
        self.assertEqual(process.options["env"]["DEEPSEEK_API_KEY"], AGENT_KEY)
        query = self._rpc(process, "session/query")
        self.assertEqual(query["id"], 2)
        self.assertEqual(query["params"], {"sessionId": session_id, "contentBlocks": [{"type": "text", "text": text}]})
        process.reply(query, kind="prompt")
        process.notify("session.status", session_id, status="running")
        process.event(session_id, "tool/call", callId="one", name="iuos_snapshot", arguments='{"domains":["scada"]}')
        step = self._event(stream, session_id)["messages"][-1]["tool_steps"][0]
        self.assertEqual(step["status"], "running")
        self.assertEqual(step["arguments"], '{"domains":["scada"]}')
        process.event(session_id, "tool/result", message={
            "toolCallId": "one", "content": [{"type": "text", "text": "读" * 900}], "isError": False,
        })
        step = self._event(stream, session_id)["messages"][-1]["tool_steps"][0]
        self.assertEqual(step["status"], "completed")
        self.assertGreaterEqual(step["latency_ms"], 0)
        self.assertEqual(step["result_preview"], "读" * 800)
        process.event(session_id, "assistant/message", message={"content": [
            {"type": "thinking", "thinking": "读取已完成。"}, {"type": "text", "text": "设备运行正常。"},
        ]})
        assistant = self._event(stream, session_id)["messages"][-1]
        self.assertEqual((assistant["thinking"], assistant["content"]), ("读取已完成。", "设备运行正常。"))
        process.event(session_id, "turn/end", reason={"kind": "completed"})
        finished = self._event(stream, session_id)
        self.assertEqual(finished["status"], "idle")
        self.assertFalse(finished["messages"][-1]["streaming"])
        self.assertGreaterEqual(finished["messages"][-1]["latency_ms"], 0)
        self.assertEqual(self._request("GET", SESSIONS, authorized=False), [finished])
        reloaded = self.make_bridge()
        self.addCleanup(reloaded.close)
        self.assertEqual(reloaded.list_sessions(), [finished])
        self.assertTrue(reloaded.public_config()["has_api_key"])

    def test_cancel_stops_query_and_can_stop_restarted_sdk_during_initialization(self):
        self._request("POST", CONFIG, {"api_key": AGENT_KEY})
        session_id, messages = self._chat()
        cancel = f"{SESSIONS}/{session_id}/cancel"
        stream = self._event_stream()
        self._request("POST", messages, {"text": "One"}, status=202)
        self.assertEqual(self._event(stream, session_id)["status"], "running")
        process = self._start_process()
        self._rpc(process, "session/query")
        self._request("POST", cancel, authorized=False, status=401)
        stopped = self._request("POST", cancel)
        self.assertEqual(stopped, self._event(stream, session_id))
        self.assertEqual((stopped["status"], stopped["messages"][-1]["streaming"]), ("idle", False))
        self.assertEqual(stopped["messages"][-1]["error"], "已取消本次生成。")
        self.assertEqual(self._request("POST", cancel), stopped)
        self.assertEqual(process.poll(), 0)
        self._request("POST", messages, {"text": "Two"}, status=202)
        self.assertEqual(self._event(stream, session_id)["status"], "running")
        restarted = self.processes.get(timeout=4)
        self._rpc(restarted, "initialize")
        self.assertEqual(self._request("POST", cancel), self._event(stream, session_id))
        self.assertEqual(restarted.poll(), 0)

    def test_cancel_one_parallel_session_keeps_other_running_session_alive(self):
        self._request("POST", CONFIG, {"api_key": AGENT_KEY})
        id_a, msg_a = self._chat()
        id_b, msg_b = self._chat()
        self._request("POST", msg_a, {"text": "Query A"}, status=202)
        proc_a = self._start_process()
        query_a = self._rpc(proc_a, "session/query")
        self.assertEqual(query_a["params"]["sessionId"], id_a)
        proc_a.reply(query_a, kind="prompt")

        self._request("POST", msg_b, {"text": "Query B"}, status=202)
        proc_b = self._start_process()
        self.assertIsNot(proc_a, proc_b)
        query_b = self._rpc(proc_b, "session/query")
        self.assertEqual(query_b["params"]["sessionId"], id_b)
        proc_b.reply(query_b, kind="prompt")

        canceled_a = self._request("POST", f"{SESSIONS}/{id_a}/cancel")
        self.assertEqual((canceled_a["status"], canceled_a["messages"][-1]["error"]), ("idle", "已取消本次生成。"))
        self.assertEqual(proc_a.poll(), 0)
        self.assertIsNone(proc_b.poll())

        proc_b.event(id_b, "assistant/message", message={"content": [{"type": "text", "text": "B completed"}]})
        proc_b.event(id_b, "turn/end", reason={"kind": "completed"})
        sessions = {item["id"]: item for item in self._request("GET", SESSIONS, authorized=False)}
        self.assertEqual((sessions[id_b]["status"], sessions[id_b]["messages"][-1]["content"]), ("idle", "B completed"))
        self.assertNotIn("error", sessions[id_b]["messages"][-1])

    def test_idle_fallback_late_response_and_unexpected_exit(self):
        self._request("POST", CONFIG, {"api_key": AGENT_KEY})
        session_id, messages = self._chat()
        stream = self._event_stream()
        self._request("POST", messages, {"text": "One"}, status=202)
        self._event(stream, session_id)
        process = self._start_process()
        process.reply(self._rpc(process, "session/query"))
        process.notify("session.status", session_id, status="idle")
        self.assertEqual(self._event(stream, session_id)["status"], "idle")
        process.notify("session.query.completed", session_id, finalResponse="Fallback", finishReason="completed")
        self.assertEqual(self._event(stream, session_id)["messages"][-1]["content"], "Fallback")

        self._request("POST", messages, {"text": "Two"}, status=202)
        self._event(stream, session_id)
        process.reply(self._rpc(process, "session/query"))
        process.event(session_id, "tool/call", callId="one", name="iuos_snapshot", arguments="{}")
        self._event(stream, session_id)
        process.exit()
        finished = self._event(stream, session_id)
        self.assertEqual(finished["status"], "idle")
        assistant = finished["messages"][-1]
        self.assertFalse(assistant["streaming"])
        self.assertIn("意外退出", assistant["error"])
        self.assertEqual(assistant["tool_steps"][0]["status"], "error")
        self.assertFalse(self._request("GET", CONFIG)["dsh_running"])

        self._request("POST", messages, {"text": "Three"}, status=202)
        self._event(stream, session_id)
        restarted = self._start_process()
        resume = self._rpc(restarted, "session/resume")
        self.assertEqual(resume["params"], {"sessionId": session_id})
        restarted.reject(resume, "session not found")
        query = self._rpc(restarted, "session/query")
        self.assertEqual(query["params"]["sessionId"], session_id)
        restarted.reply(query)
        restarted.event(session_id, "turn/end", reason={"kind": "error", "error": {"message": "SDK error"}})
        self.assertEqual(self._event(stream, session_id)["messages"][-1]["error"], "SDK error")

    def test_sdk_cleanup_preserves_initialization_failure(self):
        self._request("POST", CONFIG, {"api_key": AGENT_KEY})
        session_id, messages = self._chat()
        stream = self._event_stream()
        with patch("iuos.app.dsh_bridge.wait_for_sdk", side_effect=TimeoutError):
            self._request("POST", messages, {"text": "One"}, status=202)
            self._event(stream, session_id)
            finished = self._event(stream, session_id)
        self.assertEqual(finished["status"], "idle")
        self.assertIn("超时", finished["messages"][-1]["error"])

    def test_config_updates_restart_with_safe_custom_model_patch(self):
        self._request("POST", CONFIG, {"api_key": AGENT_KEY})
        session_id, messages = self._chat()
        stream = self._event_stream()
        self._request("POST", messages, {"text": "旧配置"}, status=202)
        self._event(stream, session_id)
        original = self._start_process()
        original.reply(self._rpc(original, "session/query"))
        for invalid in ({"api": "bad"}, {"base_url": "file:///tmp"},
                        {"base_url": "https://example.test\ninjected: value"}, {"api_key": None}):
            self._request("POST", CONFIG, invalid, status=400)
        model = 'model: "#quoted"'
        self._request("POST", CONFIG, {
            "provider_mode": "custom", "api": "anthropic-messages",
            "base_url": "https://models.example.test/v1", "model": model, "api_key": "",
        })
        self.assertEqual(original.poll(), 0)
        self._rpc(original, "shutdown")
        self.assertEqual(self._event(stream, session_id)["status"], "idle")
        self._request("POST", messages, {"text": "新配置"}, status=202)
        self._event(stream, session_id)
        custom = self._start_process(model=model, provider="iuos-custom")
        self.assertEqual(custom.options["env"]["IUOS_LLM_API_KEY"], AGENT_KEY)
        patch_file = self.state / "dsh-model.patch.yml"
        self.assertEqual(custom.command[5:], ["--patch", str(patch_file)])
        model_patch = patch_file.read_text(encoding="utf-8")
        self.assertIn("- id: llm-pi-ai", model_patch)
        self.assertIn("iuos-custom:", model_patch)
        self.assertIn('api: "anthropic-messages"', model_patch)
        self.assertIn('baseURL: "https://models.example.test/v1"', model_patch)
        self.assertIn("apiKeyEnv: IUOS_LLM_API_KEY", model_patch)
        self.assertIn(f"id: {json.dumps(model)}", model_patch)
        self.assertNotIn(AGENT_KEY, model_patch)
        custom.reply(self._rpc(custom, "session/resume"))
        custom.reply(self._rpc(custom, "session/query"))
        cleared = self._request("POST", CONFIG, {"api_key": "", "clear_api_key": True})
        self.assertFalse(cleared["has_api_key"])
        self.assertFalse(cleared["dsh_running"])
        self._rpc(custom, "shutdown")

    def test_environment_seed_and_session_cap(self):
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": AGENT_KEY}):
            bridge = self.make_bridge()
        self.addCleanup(bridge.close)
        self.assertTrue(bridge.public_config()["has_api_key"])
        first = bridge.create_session()["id"]
        for number in range(50):
            bridge.create_session(f"Chat {number}")
        sessions = bridge.list_sessions()
        self.assertEqual(len(sessions), 50)
        self.assertNotIn(first, [session["id"] for session in sessions])

    def test_command_resolves_node_entrypoint_or_launcher(self):
        launcher = self.state / "dsh.cmd"
        bin_js = self.state / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js"
        with patch("iuos.app.dsh_transport.which", return_value=str(launcher)):
            self.assertEqual(dsh_command(), [str(launcher)])
            bin_js.parent.mkdir(parents=True)
            bin_js.touch()
            self.assertEqual(dsh_command(), ["node", str(bin_js)])
