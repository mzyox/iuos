"""Stateful frePPLe routes for readback and compensation tests."""

from copy import deepcopy
import json
from urllib.parse import parse_qs, unquote, urlsplit

from iuos.adapters import FreppleApsAdapter, HttpResponse
from tests.fakes.native_transport import APS, MemoryHttp, ORIGIN, PLAN


def make_frepple(rows, *, corrupt_post=False, fail_delete=False):
    state = {"corrupt_post": corrupt_post, "fail_delete": fail_delete}

    def put(_, body):
        row = deepcopy(body[0] if isinstance(body, list) else body)
        if state["corrupt_post"] and isinstance(body, list):
            row["resources"] = []
        row["lastmodified"] = str(len(http.calls))
        rows[row["reference"]] = row
        return row

    def delete(key):
        if state["fail_delete"]:
            return HttpResponse(500, b"delete failed", {})
        return rows.pop(key, HttpResponse(404, b"", {}))

    http = MemoryHttp({
        ("GET", APS + "resource/"): [], ("GET", APS + "resourceskill/"): [],
        ("GET", APS + "calendar/"): [], ("GET", APS + "calendarbucket/"): [],
        ("GET", APS + "operationplanresource/"): [], ("GET", APS + "demand/ORD-A/"): {"quantity": "1"},
        ("GET", PLAN): lambda *_: list(rows.values()),
        ("POST", PLAN): put,
    })

    def dispatch(method, url, headers=None, json_body=None, timeout=10.0):
        parsed = urlsplit(url)
        path, query = unquote(parsed.path), parse_qs(parsed.query)
        if path.startswith(PLAN) and len(path) > len(PLAN):
            key = path[len(PLAN):].strip("/")
            http.calls.append((method, path, headers, query, json_body))
            if method == "GET":
                row = rows.get(key)
                return HttpResponse(200, json.dumps(row).encode(), {}) if row is not None else HttpResponse(404, b"", {})
            if method == "PUT":
                return HttpResponse(200, json.dumps(put(query, json_body)).encode(), {})
            if method == "DELETE":
                res = delete(key)
                return res if isinstance(res, HttpResponse) else HttpResponse(200, json.dumps(res).encode(), {})
        return MemoryHttp.request(http, method, url, headers, json_body, timeout)

    http.request = dispatch
    return FreppleApsAdapter(ORIGIN, "user", "pass", transport=http), state
