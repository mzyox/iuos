"""Loopback HTTP harness for the deterministic test adapter and standalone kit tests."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from southbound_kit.mock_receiver.validation import ValidationError
from .automotive_emitter.model import example
from .automotive_emitter.peer import Peer, error


@contextmanager
def adapter(fault=None, **settings):
    peer = Peer(fault, **settings)
    peer.token = uuid4().hex
    pending = {}

    class Handler(BaseHTTPRequestHandler):
        def handle_request(self):
            try:
                size = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(size)) if size else None
                url = urlsplit(self.path)
                name = url.path.removeprefix("/api/adapter/v1/")
                if name == "/_fixture" and self.headers.get("X-Fixture-Key") == peer.token:
                    if body["action"] == "enter":
                        cm = peer.witness(body["kind"], body["context"])
                        marker = cm.__enter__()
                        pending["active"] = cm, marker
                        status,payload = 200, marker
                        payload = {"observed":marker["observed"]}
                    elif body["action"] == "review":
                        status,payload = 200,{"approved":pending["active"][1]["approve"](body["preview"])}
                    else:
                        cm, marker = pending.pop("active")
                        cm.__exit__(None, None, None)
                        status,payload = 200, {"observed":marker["observed"]}
                elif (name in ("commits","compensations","push-once") and
                      peer.push["register"]["environment_mode"] == "production"):
                    status,payload = 403, error("PRODUCTION_WRITE_FORBIDDEN")
                elif name == "push-once":
                    # Receiving a push can synchronously pull retained events from this same adapter.
                    status,payload = peer.route(name,body)
                else:
                    with peer.lock:
                        body = body if body is not None else {k:v[0] for k,v in parse_qs(url.query).items()}
                        status,payload = peer.route(name,body)
            except ValidationError as exc:
                status,payload = 422,error("SCHEMA_INVALID")
                payload["error"].update(field_path=exc.path,message=exc.message)
            except Exception as exc:
                status,payload = 500, error("SCHEMA_INVALID", reason=str(exc))
            wire = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(wire)))
            self.end_headers()
            self.wfile.write(wire)

        do_GET = do_POST = handle_request

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1",0), Handler) as server:
        peer.url = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield peer
        finally:
            server.shutdown()
            thread.join(5)
            if pending:
                pending["active"][0].__exit__(None,None,None)
            peer.close()
