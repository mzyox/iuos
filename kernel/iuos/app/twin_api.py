"""Read-only cockpit routes and the protocol v1 observation receiver."""

from functools import lru_cache
import gzip
import json
from urllib.parse import parse_qs, urlsplit

from twin_hub.gateway import HubError, TwinHub
from .what_if_api import RUN_ROUTE


QUERY = "/api/v1/twin/"
INGEST = "/api/southbound/v1/"
ROUTES = {"register", "ingest/telemetry", "ingest/station-events", "ingest/domain-events"}


def open_twin(runtime):
    raw = runtime.config.raw_config
    options = raw.get("southbound", {})
    if not (url := options.get("adapter_url")):
        return None
    hub = TwinHub(runtime.config.state_dir, runtime.config.plant_namespace, url, runtime.events.publish,
                  source_ids=options.get("source_ids", ()),
                  poll_stale_seconds=options.get("poll_stale_seconds", raw.get("fuxa", {}).get("poll_stale_seconds", 10)))
    try:
        if hub.hot is None:
            hub.sync()
    except BaseException:
        hub.close()
        raise
    return hub


def _query(handler, hub, action):
    query = parse_qs(urlsplit(handler.path).query, keep_blank_values=True)
    if action == "replay":
        if set(query) != {"at"} or len(query["at"]) != 1:
            raise ValueError("Replay requires a single ISO-8601 at parameter")
        return hub.replay(query["at"][0])
    if query:
        raise ValueError("Unexpected twin query parameter")
    if action == "live":
        return hub.live_bytes()
    return hub.timeline()


def _unique(pairs):
    result = {}
    for key, val in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field " + key)
        result[key] = val
    return result


def _packet(handler):
    lengths = handler.headers.get_all("Content-Length", [])
    if (len(lengths) != 1 or "Transfer-Encoding" in handler.headers or
            handler.headers.get_content_type() != "application/json" or not 0 < int(lengths[0]) <= 8 * 1024**2):
        raise ValueError("Expected a sized JSON observation (maximum 8 MiB)")
    handler._body_read = True
    body = json.loads(handler.rfile.read(int(lengths[0])).decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(body, dict):
        raise ValueError("Expected a protocol object")
    return body


@lru_cache(maxsize=1)
def _hot_gzip(payload):
    return gzip.compress(payload, compresslevel=1, mtime=0)


def _send(handler, result):
    data = result if isinstance(result, bytes) else json.dumps(
        result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    headers = {"Cache-Control": "no-store", "Vary": "Accept-Encoding"}
    encodings = handler.headers.get("Accept-Encoding", "").lower().split(",")
    if len(data) >= 4096 and "gzip" in (x.strip() for x in encodings):
        data = _hot_gzip(data) if isinstance(result, bytes) else gzip.compress(data, compresslevel=1, mtime=0)
        headers["Content-Encoding"] = "gzip"
    handler._send(200, data, "application/json; charset=utf-8", **headers)


def dispatch_twin(handler):
    path = handler.route
    if not path.startswith((QUERY, INGEST)):
        return False
    query = path.startswith(QUERY)
    action = path.removeprefix(QUERY if query else INGEST)
    run = RUN_ROUTE.fullmatch(action) if query else None
    methods = ("GET", "POST") if run and run[1] is None else ("GET",) if query else ("POST",)
    hub = handler.server.twin
    if not run and action not in ({"live", "timeline", "replay"} if query else ROUTES):
        handler._error(404, "Unknown twin endpoint", close=True)
    elif handler.command not in methods:
        handler._drain_small_body()
        handler.close_connection = True
        handler._send(405, Allow=", ".join(methods))
    elif hub is None and not run:
        handler._error(503, "Configure southbound.adapter_url to enable the twin", close=True)
    else:
        try:
            if run:
                result = handler.server.what_if.request(handler, run, _packet)
            else:
                result = _query(handler, hub, action) if query else hub.receive(action, _packet(handler))
            _send(handler, result)
        except (ValueError, OSError, RecursionError) as exc:
            handler._drain_small_body()
            handler.close_connection = True
            status = exc.status if isinstance(exc, HubError) else 502 if isinstance(exc, OSError) else 422
            code = getattr(exc, "code", "UPSTREAM_UNAVAILABLE" if status >= 500 else "SCHEMA_INVALID")
            handler._json(status, {"error": dict(code=code, message=str(exc), field_path=getattr(exc, "path", "$"),
                                                retryable=status >= 500, details={})})
    return True
