"""Local HTTP interface of the native v1 reference bridge."""

from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from iuos.adapters import AdapterError, OptimisticLockError
from southbound_kit.mock_receiver.validation import ValidationError, validate
from southbound_kit.mock_receiver.wire import MAX_BODY, PLANE_B, decode, encode

from .dispatch_auth import HEADER
from .ledger import Conflict
from .events import page
from .push import push_once
from .service import NativeBridge
from .snapshot import IncompleteScadaObservation
from .writes import commit, compensate
from .v11 import read_v11


def _error(code, message, field="$", details=None):
    return {"error": dict(code=code, message=message, field_path=field, retryable=code in ("SNAPSHOT_DRIFT", "UPSTREAM_UNAVAILABLE"),
                          details=details or {})}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def send_error(self, code, message=None, explain=None):
        self._send(code, _error("UNSUPPORTED_CAPABILITY", message or str(code)))

    def _send(self, status, body):
        data = encode(body)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def _handle(self):
        try:
            # A close with unread POST data can discard the refusal response on Windows.
            if self.command == "POST" and urlsplit(self.path).path.startswith("/api/adapter/v1.1/"):
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 <= size <= MAX_BODY:
                    raise ValueError("正文长度不合要求")
                self.connection.settimeout(5)
                self.v11_body = self.rfile.read(size)
            # Push calls back into this server for the initial cut and missing pages.
            pushing = self.command == "POST" and urlsplit(self.path).path == PLANE_B + "push-once"
            with nullcontext() if pushing else self.server.bridge.lock:
                result = self._route()
            status = 200
        except ValidationError as exc:
            status, result = 422, _error(getattr(exc, "code", "SCHEMA_INVALID"), exc.message, exc.path)
        except (Conflict, OptimisticLockError) as exc:
            status, result = 409, _error(getattr(exc, "code", "STALE_REVISION"), str(exc), details=getattr(exc, "details", {}))
        except PermissionError as exc:
            status, result = 403, _error(getattr(exc, "code", "UNSUPPORTED_CAPABILITY"), str(exc))
        except KeyError as exc:
            status, result = 422, _error("SCHEMA_INVALID", "缺少请求字段或引用未知记录", "$." + str(exc.args[0]))
        except LookupError as exc:
            status, result = 404, _error("UNSUPPORTED_CAPABILITY", str(exc))
        except IncompleteScadaObservation as exc:
            status, result = 422, _error("SCHEMA_INVALID", str(exc), "$.telemetry",
                {"reason": "incomplete_scada_observation", "resource_id": exc.resource_id})
            result["error"]["retryable"] = True
        except (ValueError, UnicodeError) as exc:
            status, result = 422, _error("SCHEMA_INVALID", str(exc))
        except (AdapterError, OSError) as exc:
            status, result = 502, _error("UPSTREAM_UNAVAILABLE", str(exc))
        except Exception as exc:
            status, result = 500, _error("INTERNAL_ERROR", str(exc))
        self._send(status, result)

    def _route(self):
        service = self.server.bridge
        parts = urlsplit(self.path)
        if parts.path.startswith("/api/adapter/v1.1/"):
            return read_v11(service, self.command, parts)
        if not parts.path.startswith(PLANE_B):
            raise LookupError("未知的南向路径")
        route = parts.path.removeprefix(PLANE_B)
        markers = self.headers.get_all("X-IUOS-Validation-Probe", ())
        if service.environment_mode == "production" and markers and route in ("push-once", "commits", "compensations"):
            exc = PermissionError("生产环境禁止验收探测写入")
            exc.code = "PRODUCTION_WRITE_FORBIDDEN"
            raise exc
        if markers and markers != ["1"]:
            raise ValidationError("$.headers.X-IUOS-Validation-Probe", "探测头须为唯一的 1")
        probe = bool(markers)
        query = parse_qs(parts.query, keep_blank_values=True)
        if self.command == "GET" and route == "events":
            for field in ("stream_id", "after_sequence_no"):
                if len(query.get(field, ())) != 1 or not query[field][0].strip():
                    raise ValidationError("$." + field, "须提供唯一非空查询参数")
            if query.get("source_id", [service.config.plant_namespace]) != [service.config.plant_namespace]:
                raise ValidationError("$.source_id", "未知或重复的事件源")
            raw = query["after_sequence_no"][0]
            if not raw.isascii() or not raw.isdecimal() or len(raw) > 19 or int(raw) > 2**63-1:
                raise ValidationError("$.after_sequence_no", "须提供非负整数游标")
            after = int(raw)
            return {"events": page(service.ledger, query["stream_id"][0], after)}
        if self.command == "GET" and route == "health":
            return service.health()
        if self.command == "GET" and route == "snapshot":
            if query.get("bypass_cache", ["true"]) not in (["1"], ["true"], ["false"], ["0"]):
                raise ValueError("非法 bypass_cache")
            return service.snapshot(_ids(query, "order_ids"), _ids(query, "resource_ids"))
        forms = {"revisions": "revisions_request", "commits": "commit",
                 "compensations": "compensation", "push-once": "push_once"}
        if self.command != "POST" or route not in forms:
            raise LookupError("未知的南向操作")
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= MAX_BODY:
            raise ValueError("正文长度不合要求")
        if self.headers.get_content_type() != "application/json":
            raise ValueError("仅接受 application/json")
        body = decode(self.rfile.read(size))
        validate(forms[route], body)
        if route == "revisions":
            return {"revisions": service.snapshot(body.get("order_ids"), body.get("resource_ids"))["revisions"]}
        if route == "push-once":
            return push_once(service, body["receiver_url"], replay=True, probe=probe)
        action, send = ("commit", commit) if route == "commits" else ("compensate", compensate)
        if service.dispatch_link and (not probe or not service.test_order_id or HEADER in self.headers):
            with service.dispatch_link.signed(self.headers, action, service.config.plant_namespace, body):
                return send(service, body, False)
        return send(service, body, probe)


def _ids(query, key):
    if key not in query:
        return None
    return tuple(value for group in query.get(key, ()) for value in group.split(",") if value)


class BridgeServer(ThreadingHTTPServer):
    daemon_threads = False

    def server_close(self):
        super().server_close()
        if hasattr(self, "bridge"):
            self.bridge.ledger.close()


def create_server(config=None, *, ledger_path=None, test_order_id=None, host="127.0.0.1", port=0,
                  receiver_url=None, workstation_dispatch=None, environment_mode=None):
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("参考桥需绑定本地工作站地址")
    bridge = NativeBridge(config, ledger_path, test_order_id, receiver_url, workstation_dispatch, environment_mode)
    try:
        server = BridgeServer((host, port), Handler)
    except BaseException:
        bridge.ledger.close()
        raise
    server.bridge = bridge
    bridge.callback_url = f"http://{host}:{server.server_port}"
    return server
