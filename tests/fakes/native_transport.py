"""In-memory HTTP routes and Modbus replies shared by native adapter tests."""

import json
import struct
from urllib.parse import parse_qs, unquote, urlsplit

from iuos.adapters import HttpResponse


ORIGIN = "https://example.test"
ORDERS = "/api/resource/Work Order"
CARDS = "/api/resource/Job Card"
BOMS = "/api/resource/BOM"
APS = "/api/input/"
PLAN = APS + "manufacturingorder/"
PING = "/api/method/ping"


class MemoryHttp:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def request(self, method, url, headers=None, json_body=None, timeout=10.0):
        parsed = urlsplit(url)
        path, query = unquote(parsed.path), parse_qs(parsed.query)
        self.calls.append((method, path, headers, query, json_body))
        result = self.routes[method, path]
        if callable(result):
            result = result(query, json_body)
        if isinstance(result, HttpResponse):
            return result
        return HttpResponse(200, json.dumps(result).encode(), {})


class MemoryModbus:
    def __init__(self):
        self.calls = []

    def exchange(self, host, port, frame, timeout=10.0):
        self.calls.append((host, port, frame))
        return frame[:4] + b"\x00\x13" + frame[6:7] + b"\x03\x10" + struct.pack(">8H", *range(8))
