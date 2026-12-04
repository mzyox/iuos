"""HTTP, SSE and SDK client helpers for the local API contracts."""

from http.client import HTTPConnection
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
OPERATOR_TOKEN = "test-only-operator-token"
AGENT_KEY = "test-only-agent-key"
HEADERS = {"X-IUOS-Approval-Token": OPERATOR_TOKEN}


class DshApiClient:
    def _request(self, method, route, body=None, *, authorized=True, status=200):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
        try:
            headers = dict(HEADERS) if authorized else {}
            if body is not None:
                headers["Content-Type"] = "application/json"
                body = json.dumps(body).encode()
            conn.request(method, route, body=body, headers=headers)
            with conn.getresponse() as response:
                raw = response.read()
                self.assertEqual(response.status, status, raw)
                self.assertNotIn(OPERATOR_TOKEN.encode(), raw)
                self.assertNotIn(AGENT_KEY.encode(), raw)
                return json.loads(raw) if raw else None
        finally:
            conn.close()

    def _event_stream(self):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/v1/events")
        response = self.enterContext(conn.getresponse())
        self.assertEqual(response.headers.get_content_type(), "text/event-stream")
        self.assertEqual(response.readline(), b": connected\n")
        self.assertEqual(response.readline(), b"\n")
        return response

    def _event(self, stream, session_id):
        self.assertEqual(stream.readline(), b"event: agent.event\n")
        data = stream.readline()
        self.assertTrue(data.startswith(b"data: "))
        self.assertEqual(stream.readline(), b"\n")
        payload = json.loads(data[6:])
        self.assertEqual((payload["session_id"], payload["session"]["id"]), (session_id, session_id))
        return payload["session"]

    def _rpc(self, process, method):
        request = process.requests.get(timeout=4)
        self.assertEqual(request["method"], method)
        self.assertEqual(request["jsonrpc"], "2.0")
        return request

    def _start_process(self, *, model="deepseek-chat", provider="deepseek-official"):
        process = self.processes.get(timeout=4)
        handshake = self._rpc(process, "initialize")
        self.assertEqual(handshake["id"], 1)
        self.assertEqual(handshake["params"], {"cwd": str(ROOT), "provider": provider, "model": model})
        self.assertEqual(process.options["cwd"], ROOT)
        self.assertEqual(process.options["encoding"], "utf-8")
        env = process.options["env"]
        self.assertNotIn("IUOS_APPROVAL_TOKEN", env)
        self.assertNotIn(OPERATOR_TOKEN, env.values())
        self.assertEqual(env["DSH_HOME"], str(self.state / "dsh-home"))
        self.assertEqual(env["IUOS_MCP_URL"], f"http://127.0.0.1:{self.server.server_port}/mcp")
        self.assertEqual(process.command[:5], ["fake-dsh", "--profile", "sdk", "--patch", "dsh/cordis.patch.yml"])
        process.reply(handshake, serverInfo={"name": "fake-sdk"})
        return process


class McpApiClient:
    def _request(self, method, route, data=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            request_headers = dict(headers or {})
            if data is not None:
                request_headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode("utf-8") if data is not None else None
            connection.request(method, route, body=body, headers=request_headers)
            with connection.getresponse() as response:
                return response.status, response.headers, response.read()
        finally:
            connection.close()

    def _mcp(self, method, params=None, *, notification=False, request_id=None, status=200):
        self.request_id += 1
        body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notification:
            body["id"] = self.request_id if request_id is None else request_id
        headers = {"Mcp-Session-Id": self.session} if self.session else {}
        headers["Accept"] = "application/json, text/event-stream"
        code, response_headers, raw = self._request("POST", "/mcp", body, headers)
        self.assertEqual(code, status, raw)
        secret = self.runtime.approval_secret
        self.assertFalse(secret.encode() in raw, "MCP response body exposed the operator token")
        self.assertFalse(any(secret in value for value in response_headers.values()),
                         "MCP response headers exposed the operator token")
        if raw:
            self.assertEqual(response_headers.get_content_type(), "application/json")
        return response_headers, json.loads(raw) if raw else None

    def _initialize(self, version):
        headers, response = self._mcp("initialize", {
            "protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "contract", "version": "1"},
        })
        self.session = headers["Mcp-Session-Id"]
        self.assertTrue(self.session)
        return response["result"]

    def _tool(self, name, **arguments):
        _, response = self._mcp("tools/call", {"name": name, "arguments": arguments})
        self.assertNotIn("error", response)
        result = response["result"]
        self.assertFalse(result["isError"], result["content"])
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        return result["structuredContent"]

    def _open_events(self):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(connection.close)
        connection.request("GET", "/api/v1/events")
        response = self.enterContext(connection.getresponse())
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get_content_type(), "text/event-stream")
        self.assertEqual(response.readline(), b": connected\n")
        self.assertEqual(response.readline(), b"\n")
        return response

    def _event(self, stream, event_type):
        while line := stream.readline():
            if line.strip() and not line.startswith(b":"):
                break
        self.assertEqual(line, f"event: {event_type}\n".encode())
        data = stream.readline()
        self.assertTrue(data.startswith(b"data: "))
        self.assertEqual(stream.readline(), b"\n")
        return json.loads(data[6:])
