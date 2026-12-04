"""Unit tests for native adapter resilience discovered during live Docker E2E."""

from base64 import b64encode
from io import BytesIO
import json
import struct
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit
from zipfile import ZipFile

from iuos.adapters import FreppleApsAdapter, HttpResponse, OpenPlcAdapter
from iuos.domain import ScheduleAllocation


class _MemoryHttp:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def request(self, method, url, headers=None, json_body=None, timeout=10.0):
        parsed = urlsplit(url)
        path, query = unquote(parsed.path), parse_qs(parsed.query)
        self.calls.append((method, path, headers or {}, query, json_body))
        result = self.routes[method, path]
        if callable(result):
            result = result(query, json_body, headers or {})
        if isinstance(result, HttpResponse):
            return result
        return HttpResponse(200, json.dumps(result).encode("utf-8"), {})


class _MemoryModbus:
    def exchange(self, host, port, frame, timeout=10.0):
        return frame[:4] + b"\x00\x13" + frame[6:7] + b"\x03\x10" + struct.pack(">8H", *range(8))


class AdapterResilienceTests(unittest.TestCase):
    def test_frepple_falls_back_to_grid_writer_on_http_500(self):
        rows = {}
        grid_calls = []

        class _FakeGrid:
            def write(self, row, *, create):
                grid_calls.append((create, row["reference"], row["resources"]))
                rows[row["reference"]] = dict(row, lastmodified=str(len(grid_calls)))

        http = _MemoryHttp({
            ("GET", "/api/input/demand/O1/"): {"quantity": "1.00000000"},
            ("GET", "/api/input/manufacturingorder/"): lambda *_: list(rows.values()),
            ("GET", "/api/input/manufacturingorder/A1/"): lambda *_: rows.get("A1", HttpResponse(404, b"", {})),
            ("POST", "/api/input/manufacturingorder/"): HttpResponse(500, b"bulk error", {}),
            ("PUT", "/api/input/manufacturingorder/A1/"): HttpResponse(500, b"bulk error", {}),
            ("DELETE", "/api/input/manufacturingorder/A1/"): lambda *_: rows.pop("A1"),
            ("GET", "/api/input/operationplanresource/"): [],
        })
        aps = FreppleApsAdapter("http://aps.test", "u", "p", transport=http, grid_writer=_FakeGrid())
        alloc = ScheduleAllocation("A1", "O1", "OP1", ("M1",), "2026-12-01T08:00:00+00:00",
                                   "2026-12-01T08:30:00+00:00", 0, 30)
        receipt = aps.write_allocations([alloc], aps.read_versions(["O1"]))
        self.assertEqual(grid_calls, [(True, "A1", [{"resource": "M1", "quantity": 1}])])
        self.assertEqual(aps.read_allocations(["O1"]), (alloc,))
        aps.compensate(receipt)
        self.assertEqual(aps.read_allocations(["O1"]), ())

    def test_openplc_reauthenticates_on_jwt_422_during_compile_and_start(self):
        logins = 0
        polls = 0
        starts = 0
        running = True

        def snap(source):
            buf = BytesIO()
            with ZipFile(buf, "w") as zf:
                zf.writestr("program.st", source)
                zf.writestr("program.zip", ("pkg:" + source).encode())
            return b64encode(buf.getvalue()).decode()

        current = snap("old")

        def login(*_):
            nonlocal logins
            logins += 1
            return {"access_token": f"tok-{logins}"}

        def compile_status(_q, _b, headers):
            nonlocal polls
            polls += 1
            if polls == 1:
                return HttpResponse(422, b'{"msg":"nbf"}', {})
            return {"status": "SUCCESS"}

        def start_plc(_q, _b, headers):
            nonlocal starts, running
            starts += 1
            if starts == 1:
                return HttpResponse(422, b'{"msg":"nbf"}', {})
            running = True
            return {"status": "START:OK"}

        def upload(_q, body, _h):
            nonlocal current, running
            running = False
            current = snap("new")
            return {"UploadFileFail": "", "CompilationStatus": "COMPILING"}

        http = _MemoryHttp({
            ("POST", "/api/login"): login,
            ("GET", "/api/status"): lambda *_: {"status": "STATUS:RUNNING" if running else "STATUS:STOPPED"},
            ("GET", "/api/project-snapshot"): lambda *_: {"contentBase64": current},
            ("POST", "/api/upload-file"): upload,
            ("GET", "/api/compilation-status"): compile_status,
            ("GET", "/api/start-plc"): start_plc,
        })
        plc = OpenPlcAdapter("https://plc.test", transport=http, modbus=_MemoryModbus(), resource_id="M1")
        before = plc.read_control(["M1"])[0].program_version
        with patch.object(plc._program, "compile", return_value=b"pkg:new"):
            receipt = plc.apply_program("M1", "new", before)
        self.assertEqual(polls, 2)
        self.assertEqual(starts, 2)
        self.assertGreaterEqual(logins, 5)
        self.assertTrue(running)
        self.assertNotEqual(receipt.after_versions["M1"], before)


if __name__ == "__main__":
    unittest.main()
