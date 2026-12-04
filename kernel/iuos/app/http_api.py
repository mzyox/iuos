"""Threaded HTTP endpoints for MCP and the operator cockpit."""

from hmac import compare_digest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from mimetypes import guess_type
from pathlib import Path
from queue import Empty
import re
import sqlite3
from threading import Event, Thread
from urllib.parse import unquote, urlsplit

from iuos.domain import canonical_json
from iuos.ring0 import Ring0Error

from .twin_api import dispatch_twin, open_twin
from .what_if_api import WhatIfSession
from .operator_api import stage_operator
from .agent_api import dispatch_agent
from .mcp_server import McpRouter
from .cockpit_state import _health, _state
from ._reports import ReportQueryError


_DECISION = re.compile(r"/api/v1/approvals/([^/]+)/decision")
_APPROVAL_HEADER = "X-IUOS-Approval-Token"
_MAX_BODY_BYTES = 1024 * 1024
_KEEPALIVE_SECONDS = 10


def _local_origin(origin):
    if origin is None:
        return False
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    return (parsed.scheme in ("http", "https") and parsed.hostname in ("localhost", "127.0.0.1", "::1")
            and parsed.username is None and not (parsed.path or parsed.query or parsed.fragment))


def _reject_constant(value):
    raise ValueError("Invalid JSON constant")


class _KernelHTTPServer(ThreadingHTTPServer):
    def __init__(self, address, runtime, static_dir):
        self.twin = None
        self.runtime = runtime
        self.mcp = McpRouter(runtime)
        self.static_dir = Path(static_dir).resolve() if static_dir is not None else None
        self.stopping = Event()
        super().__init__(address, _Handler)
        try:
            self.twin = open_twin(runtime)
            self.what_if = WhatIfSession(runtime, self.twin)
        except BaseException:
            self.server_close()
            raise
        host = "127.0.0.1" if address[0] in ("", "0.0.0.0") else address[0]
        runtime.dsh_bridge.set_mcp_url(f"http://{host}:{self.server_port}/mcp")

    def server_close(self):
        self.stopping.set()
        super().server_close()
        if self.twin is not None:
            self.twin.close()
            self.twin = None


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def parse_request(self):
        self._body_read = False
        return super().parse_request()

    @property
    def route(self):
        return self.path.partition("?")[0]

    def end_headers(self):
        origin = self.headers.get("Origin")
        self.send_header("Vary", "Origin")
        if _local_origin(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers",
                             f"Content-Type, MCP-Protocol-Version, Mcp-Session-Id, {_APPROVAL_HEADER}")
            self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id")
        super().end_headers()

    def _send(self, status, data=b"", content_type=None, **headers):
        self.send_response(status)
        if content_type is not None:
            self.send_header("Content-Type", content_type)
        if status != HTTPStatus.NO_CONTENT:
            self.send_header("Content-Length", str(len(data)))
        if self.close_connection:
            self.send_header("Connection", "close")
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _json(self, status, payload, **headers):
        self._send(status, canonical_json(payload).encode("utf-8"), "application/json", **headers)

    def _drain_small_body(self):
        if getattr(self, "_body_read", False):
            return
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) == 1 and "Transfer-Encoding" not in self.headers:
            try:
                size = int(lengths[0])
            except ValueError:
                return
            if 0 < size <= _MAX_BODY_BYTES:
                self._body_read = True
                self.rfile.read(size)

    def _error(self, status, message, *, close=False):
        if close:
            self._drain_small_body()
            self.close_connection = True
        self._json(status, {"error": message})

    def _read_json(self):
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or "Transfer-Encoding" in self.headers:
            self.close_connection = True
            raise ValueError("Expected one Content-Length header")
        size = int(lengths[0])
        if not 0 < size <= _MAX_BODY_BYTES:
            self.close_connection = True
            raise ValueError("Invalid JSON body size")
        self._body_read = True
        return json.loads(self.rfile.read(size).decode("utf-8"), parse_constant=_reject_constant)

    def _mcp_origin_allowed(self):
        origin = self.headers.get("Origin")
        if origin is None or _local_origin(origin):
            return True
        self._error(HTTPStatus.FORBIDDEN, "Invalid MCP origin", close=True)
        return False

    def do_OPTIONS(self):
        if self.route != "/mcp" or self._mcp_origin_allowed():
            self._send(HTTPStatus.NO_CONTENT)

    def do_GET(self):
        runtime = self.server.runtime
        match self.route:
            case "/mcp":
                if self._mcp_origin_allowed():
                    self._send(HTTPStatus.METHOD_NOT_ALLOWED, Allow="POST, DELETE, OPTIONS")
            case "/api/health":
                self._json(HTTPStatus.OK, _health(runtime))
            case "/api/v1/state":
                try:
                    payload = _state(runtime, urlsplit(self.path).query)
                except ReportQueryError:
                    self._error(HTTPStatus.BAD_REQUEST, "Invalid report query")
                except Exception:
                    self._error(HTTPStatus.SERVICE_UNAVAILABLE, "Could not read live plant state")
                else:
                    self._json(HTTPStatus.OK, payload)
            case "/api/v1/operator/context":
                if self._require_operator_token():
                    self._json(HTTPStatus.OK, {"plant_namespace": runtime.config.plant_namespace})
            case "/api/v1/operator/retention":
                if self._require_operator_token():
                    from iuos.engine._prerequisites import retention_alerts
                    self._json(HTTPStatus.OK, retention_alerts(runtime.coordinator))
            case "/api/v1/reconciliation":
                try:
                    self._json(HTTPStatus.OK, runtime.coordinator.reconciliation())
                except (OSError, sqlite3.Error, ValueError):
                    self._error(HTTPStatus.SERVICE_UNAVAILABLE, "Reconciliation evidence unavailable")
            case "/api/v1/approvals":
                try:
                    tickets = runtime.coordinator.list_tickets()
                except (OSError, sqlite3.Error):
                    self._error(HTTPStatus.SERVICE_UNAVAILABLE, "Approval storage unavailable")
                else:
                    self._json(HTTPStatus.OK, tickets)
            case "/api/v1/events":
                self._events()
            case route:
                if dispatch_twin(self) or dispatch_agent(self):
                    return
                if route.startswith("/api/") or not self._static(route):
                    self._error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self):
        if self.route == "/mcp":
            if self._mcp_origin_allowed():
                self._mcp()
        elif self.route == "/api/v1/shutdown":
            self._shutdown()
        elif self.route == "/api/v1/operator/stage":
            stage_operator(self)
        elif match := _DECISION.fullmatch(self.route):
            self._decide(unquote(match[1]))
        elif not dispatch_twin(self) and not dispatch_agent(self):
            self._error(HTTPStatus.NOT_FOUND, "Not found", close=True)

    def do_DELETE(self):
        if self.route == "/mcp":
            if self._mcp_origin_allowed():
                self.server.mcp.end_session(self.headers.get("Mcp-Session-Id"))
                self._send(HTTPStatus.NO_CONTENT)
        elif not dispatch_twin(self) and not dispatch_agent(self):
            self._error(HTTPStatus.NOT_FOUND, "Not found", close=True)

    def _mcp(self):
        try:
            body = self._read_json()
        except (ValueError, RecursionError):
            self._json(HTTPStatus.BAD_REQUEST, {
                "jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"},
            })
            return
        status, payload, session = self.server.mcp.handle_jsonrpc(body, self.headers)
        headers = {"Mcp-Session-Id": session} if session else {}
        if payload is None:
            self._send(status, **headers)
        else:
            self._json(status, payload, **headers)

    def _require_operator_token(self):
        secret = self.server.runtime.approval_secret
        tokens = self.headers.get_all(_APPROVAL_HEADER, [])
        if secret and len(tokens) == 1 and compare_digest(tokens[0].encode(), secret.encode()):
            return True
        self._error(HTTPStatus.UNAUTHORIZED, "Operator approval token required", close=True)
        return False

    def _shutdown(self):
        if not self._require_operator_token():
            return
        self._drain_small_body()
        self.close_connection = True
        self.server.stopping.set()
        with self.server.runtime.operation_lock:
            pass
        self._json(HTTPStatus.OK, {"stopping": True})
        Thread(target=self.server.shutdown, daemon=True).start()

    def _decide(self, approval_id):
        if not self._require_operator_token():
            return
        runtime = self.server.runtime
        secret = runtime.approval_secret
        try:
            body = self._read_json()
            if not isinstance(body, dict) or type(body.get("approved")) is not bool:
                raise ValueError("approved must be a boolean")
            if body.keys() - {"approved", "actor", "decision_note"}:
                raise ValueError("Unsupported approval decision fields")
            actor = body.get("actor", "operator")
            note = body.get("decision_note", "")
            if not isinstance(actor, str) or not isinstance(note, str) or not actor.replace(secret, "").strip():
                raise ValueError("actor and decision_note must be strings, with a nonempty actor")
        except (ValueError, RecursionError) as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        try:
            with runtime.operation_lock:
                if self.server.stopping.is_set():
                    self._error(HTTPStatus.SERVICE_UNAVAILABLE, "The kernel is shutting down")
                    return
                ticket = runtime.coordinator.decide(
                    approval_id, body["approved"], actor.replace(secret, ""), note.replace(secret, ""),
                    on_progress=lambda payload: runtime.events.publish("saga.progress", payload),
                )
        except KeyError:
            self._error(HTTPStatus.NOT_FOUND, "Approval not found")
        except (ValueError, Ring0Error):
            self._error(HTTPStatus.CONFLICT, "Approval could not be resolved")
        except (OSError, sqlite3.Error):
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "Approval storage unavailable. Check the recorded decision status.")
        else:
            self._json(HTTPStatus.OK, ticket)

    def _events(self):
        self.close_connection = True
        with self.server.runtime.events.subscribe() as events:
            try:
                self.connection.settimeout(_KEEPALIVE_SECONDS)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b": connected\n\n")
                while not self.server.stopping.is_set():
                    try:
                        event, data = events.get(timeout=_KEEPALIVE_SECONDS)
                    except Empty:
                        self.wfile.write(b": keepalive\n\n")
                    else:
                        self.wfile.write(f"event: {event}\ndata: {canonical_json(data)}\n\n".encode("utf-8"))
            except OSError:
                pass

    def _static(self, route):
        root = self.server.static_dir
        if root is None:
            return False
        try:
            path = (root / (unquote(route).lstrip("/") or "index.html")).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                return False
            data = path.read_bytes()
        except (OSError, ValueError):
            return False
        self._send(HTTPStatus.OK, data, guess_type(path.name)[0] or "application/octet-stream")
        return True


def create_http_server(runtime, host=None, port=None, static_dir=None) -> ThreadingHTTPServer:
    host = runtime.config.host if host is None else host
    port = runtime.config.port if port is None else port
    return _KernelHTTPServer((host, port), runtime, static_dir)
