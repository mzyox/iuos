"""Minimal paged Plane B history with a configurable retention frontier."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from urllib.parse import parse_qs, urlsplit


@contextmanager
def archive(events, snapshot=None, *, expired=False, scope_events=False):
    queries = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path)
            query = parse_qs(path.query)
            queries.append((path.path, query))
            if path.path == "/api/adapter/v1/events":
                after = int(query["after_sequence_no"][0])
                entries = [row for row in events if row["body"]["sequence_no"] > after]
                if scope_events:
                    entries = [row for row in entries if row["body"]["stream_id"] == query["stream_id"][0]
                               and row["body"]["source_id"] == query["source_id"][0]]
                status, body = (410, {"error": {}}) if expired else (200, {"events": entries[:1]})
            elif path.path == "/api/adapter/v1/snapshot" and query == {"bypass_cache": ["true"]}:
                status, body = 200, snapshot
            else:
                status, body = 404, {}
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(.02,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", queries
        finally:
            server.shutdown()
            thread.join()
