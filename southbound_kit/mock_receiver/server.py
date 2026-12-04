"""HTTP service, packet stream and workstation dashboard commands."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit

from .errors import error
from .probe_io import read_snapshot
from .runner import RunnerBusy, dispatch_probe, run_conformance
from .state import ROUTES, ReceiverState
from .validation import ValidationError, validation_mode
from .wire import MAX_BODY, PLANE_A, base_url, decode, encode


ASSETS = {"/": ("dashboard.html", "text/html"), "/dashboard.js": ("dashboard.js", "text/javascript"),
          "/dashboard.css": ("dashboard.css", "text/css")}
CSP = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'"


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(120)

    def log_message(self, *args):
        pass  # Packets and status codes are recorded in the inspector.

    def send_bytes(self, status, data, mime, *, download=False):
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", CSP)
        if download:
            self.send_header("Content-Disposition", 'attachment; filename="southbound-certificate.json"')
        self.end_headers()
        self.wfile.write(data)

    def json(self, status, data, **kwargs):
        if status >= 400 and "error" not in data:
            data = error("SCHEMA_INVALID", data.get("message", "无效的请求"), data.get("path", "$"))
        self.send_bytes(status, encode(data), "application/json", **kwargs)

    def send_error(self, code, message=None, explain=None):
        self.json(code, error("SCHEMA_INVALID", message or self.responses.get(code, ("HTTP error",))[0]))

    def trusted_host(self):
        address, port = self.connection.getsockname()[:2]
        host = self.headers.get("Host", "")
        allowed = {urlsplit(self.server.base_url).netloc.lower(), f"{address}:{port}"}
        if address == "127.0.0.1":
            allowed.add(f"localhost:{port}")
        return host.lower() in allowed

    def do_GET(self):
        if not self.trusted_host():
            return self.json(403, {"message": "主机名不匹配"})
        path = urlsplit(self.path).path
        if path in ASSETS:
            filename, mime = ASSETS[path]
            return self.send_bytes(200, Path(__file__).with_name(filename).read_bytes(), mime)
        if path == "/api/mock/events":
            return self.events()
        if path == "/api/mock/state":
            return self.json(200, self.server.state.overview())
        if path == "/api/mock/journal":
            return self.json(200, {"events": self.server.state.journal.history(200)})
        if path == "/api/mock/certificate":
            report = self.server.state.report
            if report and report["conformance_passed"]:
                return self.json(200, report, download=True)
            return self.json(404, {"message": "当前目标尚无六关全部通过的证书"})
        self.json(404, {"message": "未知路径"})

    def events(self):
        try:
            seq = max(0, int(self.headers.get("Last-Event-ID", "0")))
        except ValueError:
            return self.json(400, {"message": "事件游标无效"})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.wfile.write(b": connected\n\n")
        self.wfile.flush()
        state = self.server.state
        if seq > state.cursor:
            seq = 0
        try:
            while not state.stopping:
                rows = state.since(seq, 8)
                if not rows:
                    self.wfile.write(b": heartbeat\n\n")
                for row in rows:
                    seq = row["seq"]
                    self.wfile.write(f"id: {seq}\ndata: ".encode() + encode(row) + b"\n\n")
                self.wfile.flush()
        except OSError:
            return

    def read_body(self):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("Content-Type 应为 application/json")
        if self.headers.get("Transfer-Encoding"):
            raise ValueError("请提供 Content-Length")
        length = int(self.headers.get("Content-Length", "-1"))
        if not 0 <= length <= MAX_BODY:
            raise ValueError("请求正文应在 8 MiB 以内")
        raw = self.rfile.read(length)
        return decode(raw)

    def do_POST(self):
        path = urlsplit(self.path).path
        origin = self.headers.get("Origin")
        if not self.trusted_host() or (origin and origin != "http://" + self.headers.get("Host", "")):
            return self.json(403, {"message": "跨来源操作已拒绝"})
        try:
            body = self.read_body()
        except (ValueError, RecursionError) as exc:
            reply = error("SCHEMA_INVALID", f"JSON 请求无效，{exc}")
            self.server.state.emit("packet", route=path, body=None, result=reply, status=422)
            return self.json(422, reply)
        if path.startswith(PLANE_A) and path[len(PLANE_A):] in ROUTES:
            status, reply = self.server.state.ingest(path[len(PLANE_A):], body)
        elif path.startswith("/api/mock/"):
            try:
                status, reply = self.mock_command(path.removeprefix("/api/mock/"), body)
            except RunnerBusy as exc:
                status, reply = 409, error("STALE_REVISION", str(exc), retryable=True)
            except ValidationError as exc:
                status, reply = 422, error("SCHEMA_INVALID", exc.message, exc.path)
            except (KeyError, OSError, ValueError, TypeError) as exc:
                if str(exc).startswith("PRODUCTION_WRITE_FORBIDDEN"):
                    status, reply = 403, error("PRODUCTION_WRITE_FORBIDDEN", str(exc), "$.environment_mode")
                else:
                    status, reply = 422, error("SCHEMA_INVALID", str(exc))
        else:
            status, reply = 404, {"message": "未知路径"}
        self.json(status, reply)

    def mock_command(self, action, body):
        if not isinstance(body, dict):
            raise ValueError("请求应为 JSON 对象")
        state = self.server.state
        if action not in ("adapter", "snapshot", "run", "dispatch", "resume"):
            return 404, {"message": "未知操作"}
        address = base_url(body.get("adapter_url") or state.adapter_url)
        if action == "adapter":
            if not state.run_lock.acquire(blocking=False):
                raise RunnerBusy("验收运行中，暂时无法切换地址")
            try:
                state.select(address)
                return 200, state.overview()
            finally:
                state.run_lock.release()
        if action == "resume":
            return 200, state.resume(body["plant_namespace"], body["source_id"], body["stream_id"])
        strict = body.get("strict_unknown_fields", state.strict_unknown_fields)
        if type(strict) is not bool:
            raise ValidationError("$.strict_unknown_fields", "需要布尔值")
        if action == "snapshot":
            with validation_mode(strict):
                return 200, read_snapshot(address)
        if action == "run":
            return 200, run_conformance(address, self.server, strict_unknown_fields=strict)
        return 200, dispatch_probe(address, self.server, strict_unknown_fields=strict)


@contextmanager
def running_receiver(host="127.0.0.1", port=0, *, public_url=None, push_timeout=12, db_path=None,
                     witness=None, strict_unknown_fields=False):
    with TemporaryDirectory(prefix="iuos-receiver-") as temp, ThreadingHTTPServer((host, port), Handler) as server:
        assigned = server.server_port
        server.base_url = base_url(public_url) if public_url else f"http://{host if host != '0.0.0.0' else '127.0.0.1'}:{assigned}"
        server.state = ReceiverState(db_path if db_path is not None else Path(temp, "receiver.sqlite3"),
                                     strict_unknown_fields=strict_unknown_fields)
        server.witness = witness
        server.push_timeout = push_timeout
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.08}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            with server.state.changed:
                server.state.stopping = True
                server.state.changed.notify_all()
            server.shutdown()
            thread.join()
            server.state.journal.close()
