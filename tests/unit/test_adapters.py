"""Exercise native adapter contracts without contacting industrial systems."""

from base64 import b64encode
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from io import BytesIO
import json
from pathlib import Path
import tomllib
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from zipfile import ZipFile

from iuos.adapters import (
    AdapterError, ERPNextCappAdapter, ERPNextMesAdapter, ERPNextOrderAdapter, FreppleApsAdapter,
    FuxaScadaAdapter, HttpResponse, OpenPlcAdapter, OptimisticLockError, ReadBackMismatchError,
    UrllibHttpTransport, build_native_adapters, build_read_holding_registers_frame,
    parse_holding_registers_response,
)
from iuos.domain import OperationalState, ResourceDimension, ScheduleAllocation
from iuos.ports import AdapterBundle

from tests.fakes.native_transport import APS, BOMS, CARDS, MemoryHttp, MemoryModbus, ORDERS, ORIGIN, PING, PLAN


class ErpTests(unittest.TestCase):
    def test_order_read_health_and_filters(self):
        http = MemoryHttp({("GET", PING): {"message": "pong"}, ("GET", ORDERS): {"data": [{
            "name": "A", "production_item": "plate", "qty": 4.0, "bom_no": "BOM-A",
            "planned_end_date": "2026-11-30 10:30:00", "sales_order": "S1", "priority": 3,
        }]}})
        adapter = ERPNextOrderAdapter(ORIGIN, "key", "secret", "site", transport=http)
        self.assertTrue(adapter.health().ready)
        (order,) = adapter.read_orders(["A"])
        self.assertEqual((order.order_id, order.item_id, order.quantity, order.process_id),
                         ("A", "plate", 4, "BOM-A"))
        self.assertEqual((order.due_at, order.due_minutes, order.priority, order.external_id),
                         ("2026-11-30 10:30:00", 150, 3, "S1"))
        _, _, headers, query, _ = http.calls[-1]
        self.assertEqual(headers, {"Authorization": "token key:secret", "Host": "site"})
        self.assertEqual(json.loads(query["filters"][0]), [["name", "in", ["A"]]])
        http.routes["GET", PING] = HttpResponse(503, b"", {})
        self.assertFalse(adapter.health().ready)

    def test_capp_filters_draft_list_and_changed_detail(self):
        http = MemoryHttp({("GET", PING): {"message": "pong"}, ("GET", BOMS): {"data": [
            {"name": "draft", "docstatus": 0}, {"name": "BOM-A", "docstatus": 1},
            {"name": "changed", "docstatus": 1},
        ]}, ("GET", BOMS + "/changed"): {"data": {"docstatus": 2}},
            ("GET", BOMS + "/BOM-A"): {"data": {
                "name": "BOM-A", "docstatus": 1, "modified": "v1",
                "custom_iuos_parameters": '{"feed_mm_min": 100}',
                "operations": [
                    {"operation": "mill", "time_in_mins": 17.5, "sequence_id": 1,
                     "workstation_type": "mill", "custom_iuos_capabilities": "3-axis"},
                    {"operation": "polish", "time_in_mins": 8, "sequence_id": 2},
                ],
            }}})
        adapter = ERPNextCappAdapter(ORIGIN, transport=http)
        self.assertTrue(adapter.health().ready)
        (process,) = adapter.read_processes()
        self.assertEqual((process.process_id, process.version, process.parameters["feed_mm_min"]),
                         ("BOM-A", "v1", 100))
        self.assertEqual(process.operations[0].duration_min, 18)
        self.assertEqual(process.operations[0].required_roles, ("mill",))
        self.assertEqual(process.operations[0].required_capabilities, {"3-axis"})
        self.assertEqual(process.operations[1].predecessor_ids, ("mill",))
        self.assertEqual(json.loads(http.calls[1][3]["filters"][0]), [["docstatus", "=", 1]])

    def _mes(self):
        card = {"name": "J1", "work_order": "A", "operation": "mill", "status": "Open",
                "total_completed_qty": 0, "workstation": "old", "modified": "2026-11-30 09:00:00",
                "custom_iuos_process_version": "v1"}

        def put(_, body):
            if card["modified"] != body["modified"]:
                return HttpResponse(417, b"", {})
            card.update(body, modified=card["modified"] + "1")
            return {"data": card}

        http = MemoryHttp({("GET", CARDS): {"data": [card]}, ("GET", CARDS + "/J1"): {"data": card},
                           ("PUT", CARDS + "/J1"): put, ("GET", PING): {"message": "pong"}})
        return ERPNextMesAdapter(ORIGIN, transport=http), http, card

    def test_mes_write_conflict_and_compensation(self):
        adapter, http, card = self._mes()
        self.assertTrue(adapter.health().ready)
        original, = adapter.read_executions(["A"])
        self.assertEqual((original.execution_id, original.operation_id, original.state), ("J1", "mill", "scheduled"))
        wanted = replace(original, resource_id="new", process_version="v2")
        before = adapter.read_versions(["A"])
        with self.assertRaises(OptimisticLockError):
            adapter.write_executions([wanted], {"A": "old"})
        self.assertFalse(any(call[0] == "PUT" for call in http.calls))
        receipt = adapter.write_executions([wanted], before)
        self.assertEqual((receipt.adapter, receipt.before_versions), ("execution", before))
        self.assertNotEqual(receipt.after_versions, before)
        self.assertEqual(adapter.read_executions(["A"]), (wanted,))
        adapter.compensate(receipt)
        self.assertEqual(card["workstation"], "old")
        self.assertEqual(adapter.read_executions(["A"]), (original,))

    def test_mes_readback_mismatch_rolls_back_partial_write(self):
        adapter, http, card = self._mes()
        original, = adapter.read_executions(["A"])

        def bad_put(_, body):
            card.update(body, workstation="old")
            return {"data": dict(card, **body)}

        http.routes["PUT", CARDS + "/J1"] = bad_put
        with self.assertRaises(ReadBackMismatchError):
            adapter.write_executions([replace(original, resource_id="new", process_version="v2")],
                                     adapter.read_versions(["A"]))
        self.assertEqual(adapter.read_executions(["A"]), (original,))

class FreppleTests(unittest.TestCase):
    def setUp(self):
        self.rows = {}
        self.http = MemoryHttp({
            ("GET", APS + "resource/"): self._resource_page,
            ("GET", APS + "resourceskill/"): [{"resource": "M1", "skill": "3-axis"}],
            ("GET", APS + "calendar/"): [{"name": "shift", "defaultvalue": "2"}],
            ("GET", APS + "calendarbucket/"): [],
            ("GET", APS + "operationplanresource/"): [],
            ("GET", APS + "demand/A/"): {"quantity": "11"},
            ("GET", PLAN): lambda *_: list(self.rows.values()),
            ("POST", PLAN): self._put, ("PUT", PLAN + "P1/"): self._put,
            ("GET", PLAN + "P1/"): lambda *_: self.rows.get("P1", HttpResponse(404, b"", {})),
            ("DELETE", PLAN + "P1/"): lambda *_: self.rows.pop("P1"),
        })
        self.aps = FreppleApsAdapter(ORIGIN, "user", "pass", transport=self.http)
        self.wanted = ScheduleAllocation("P1", "A", "mill", ("M1",), "2026-11-30T09:00:00+00:00",
                                         "2026-11-30T09:18:00+00:00", 60, 78)

    def _resource_page(self, query, _):
        if query:
            return {"results": [], "next": None}
        return {"results": [{"name": "M1", "category": "mill", "maximum_calendar": "shift",
                             "power_kw": "4.5", "cycle_time_min": 12}],
                "next": "/api/input/resource/?page=2"}

    def _put(self, _, body):
        row = deepcopy(body[0] if isinstance(body, list) else body)
        row["lastmodified"] = str(len(self.http.calls))
        self.rows[row["reference"]] = row
        return row

    def test_independent_resource_reads_overlap_and_preserve_pagination(self):
        from threading import Barrier

        pair = Barrier(2, timeout=2)
        original = self.aps.rows

        def synchronized(model, query=None):
            pair.wait()
            yield from original(model, query)

        with patch.object(self.aps, "rows", synchronized):
            resource, = self.aps.read_resources(["M1"])
        self.assertEqual((resource.capacity, resource.capabilities), (2, {"3-axis"}))

    def test_resources_map_paginated_skills_and_capacity(self):
        self.assertTrue(self.aps.health().ready)
        (resource,) = self.aps.read_resources(["M1"])
        self.assertEqual(resource.dimension, ResourceDimension.EQUIPMENT)
        self.assertEqual((resource.role, resource.state, resource.capacity), ("mill", OperationalState.IDLE, 2))
        self.assertEqual(resource.capabilities, {"3-axis"})
        self.assertEqual(resource.metrics, {"power_kw": 4.5, "cycle_time_min": 12.0})

    def test_create_update_conflict_and_restore(self):
        before = self.aps.read_versions(["A"])
        with self.assertRaises(OptimisticLockError):
            self.aps.write_allocations([self.wanted], {"A": "wrong"})
        self.assertFalse(self.rows)
        creation = self.aps.write_allocations([self.wanted], before)
        self.assertEqual(self.aps.read_allocations(["A"]), (self.wanted,))
        self.assertEqual(self.rows["P1"]["quantity"], "11")
        self.assertNotEqual(creation.after_versions, before)
        changed = replace(self.wanted, ends_at="2026-11-30T09:20:00+00:00", end_min=80)
        update = self.aps.write_allocations([changed], creation.after_versions)
        self.assertEqual(self.aps.read_allocations(["A"]), (changed,))
        self.aps.compensate(update)
        self.assertEqual(self.aps.read_allocations(["A"]), (self.wanted,))
        with self.assertRaises(OptimisticLockError):
            self.aps.compensate(creation)
        self.aps.compensate(creation, reviewed=self.aps.recovery_preview(creation))
        self.aps.compensate(creation)

    def test_bad_read_back_removes_unverified_creation(self):
        def put(_, body):
            return self._put(None, dict(body[0], resources=[]))

        self.http.routes["POST", PLAN] = put
        with self.assertRaises(ReadBackMismatchError):
            self.aps.write_allocations([self.wanted], self.aps.read_versions(["A"]))
        self.assertFalse(self.rows)

class FuxaTests(unittest.TestCase):
    def test_tag_mapping_resource_filter_and_staleness(self):
        values = {"state": "Running", "spindle_temp_c": 55.5, "alarm_code": 0, "power_kw": 3.2}
        project = {"devices": {rid: {"name": rid, "tags": {
            f"{rid}-{name}": {"name": name} for name in values}} for rid in ("fresh", "stale")}}
        now = datetime.now(UTC)

        def read(query, _):
            rows = []
            for key in json.loads(query["ids"][0]):
                resource, name = key.split("-", 1)
                time = now if resource == "fresh" else now - timedelta(seconds=60)
                rows.append({"id": key, "value": values[name], "timestamp": int(time.timestamp() * 1000)})
            return rows

        http = MemoryHttp({("GET", "/api/settings"): {}, ("GET", "/api/project"): project,
                           ("GET", "/api/getTagValue"): read})
        scada = FuxaScadaAdapter(ORIGIN, transport=http)
        self.assertTrue(scada.health().ready)
        fresh, stale = scada.read_telemetry(["stale", "fresh"])
        self.assertEqual(fresh.state, OperationalState.RUNNING)
        self.assertEqual(fresh.measurements, {k: v for k, v in values.items() if k != "state"})
        self.assertIs(stale.measurements["stale"], True)
        self.assertEqual(scada.read_telemetry(["other"]), ())

class OpenPlcTests(unittest.TestCase):
    def setUp(self):
        self.original, self.changed = "old ST", "new ST"
        self.snapshot = self._snapshot(self.original)
        self.modbus = MemoryModbus()
        self.uploads = []
        self.corrupt = False
        self.running = True
        self.http = MemoryHttp({
            ("POST", "/api/login"): {"access_token": "token"},
            ("GET", "/api/status"): lambda *_: {"status": "STATUS:RUNNING" if self.running else "STATUS:STOPPED"},
            ("GET", "/api/project-snapshot"): lambda *_: {"contentBase64": self.snapshot},
            ("GET", "/api/compilation-status"): {"status": "SUCCESS"},
            ("GET", "/api/start-plc"): self._start,
            ("POST", "/api/upload-file"): self._upload,
        })
        self.plc = OpenPlcAdapter(ORIGIN, transport=self.http, modbus=self.modbus, resource_id="M1")

    def _snapshot(self, source):
        data = BytesIO()
        with ZipFile(data, "w") as archive:
            archive.writestr("program.st", source)
            archive.writestr("program.zip", ("package " + source).encode())
        return b64encode(data.getvalue()).decode()

    def _start(self, *_):
        self.running = True
        return {"status": "START:OK"}

    def _upload(self, _, body):
        mime = self.http.calls[-1][2]["Content-Type"]
        parts = list(BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {mime}\r\n\r\n".encode() + body).iter_parts())
        self.running = False
        blob = parts[1].get_payload(decode=True)
        with ZipFile(BytesIO(blob)) as archive:
            source = archive.read("program.st").decode()
        self.uploads.append(source)
        self.snapshot = (self._snapshot("corrupt") if self.corrupt and source == self.changed
                         else b64encode(blob).decode())
        return {"UploadFileFail": "", "CompilationStatus": "COMPILING"}

    def test_modbus_wire_format_and_errors(self):
        request = build_read_holding_registers_frame(0xAA55, 1, 4, 8)
        self.assertEqual(request, bytes.fromhex("aa55 0000 0006 01 03 0004 0008"))
        self.assertEqual(len(request), 12)
        reply = self.modbus.exchange("plc", 1502, request)
        self.assertEqual(len(reply), 25)
        self.assertEqual(parse_holding_registers_response(reply, 0xAA55, 8), tuple(range(8)))
        for frame, tx_id in ((reply, 0), (reply[:-1], 0xAA55), (bytes.fromhex("aa5500000003018302"), 0xAA55)):
            with self.assertRaises(AdapterError):
                parse_holding_registers_response(frame, tx_id, 8)
        self.assertTrue(self.plc.health().ready)
        sample, = self.plc.read_control(["M1"])
        self.assertEqual(sample.registers, {str(i): i for i in range(8)})
        self.assertEqual(self.modbus.calls[-1][:2], ("127.0.0.1", 1502))

    def test_cell_snapshots_program_lock_readback_and_restore(self):
        self.plc = OpenPlcAdapter(ORIGIN, transport=self.http, modbus=self.modbus, resource_ids=("M1", "M2", "M3"))
        self.assertEqual(self.plc.read_control(["other"]), ())
        first, third = self.plc.read_control(["M3", "M1", "other"])
        self.assertEqual((first.resource_id, third.resource_id), ("M1", "M3"))
        self.assertEqual((first.program_version, first.observed_at, first.registers),
                         (third.program_version, third.observed_at, third.registers))
        self.assertEqual(len(self.modbus.calls), 1)
        before = first.program_version
        with self.assertRaises(AdapterError):
            self.plc.apply_program("other", self.changed, before)
        with self.assertRaisesRegex(ValueError, "Missing equipment"):
            self.plc.apply_program("M2", self.changed, before)
        cell = ("M1", "M2", "M3")
        with self.assertRaises(OptimisticLockError):
            self.plc.apply_program(cell, self.changed, "wrong")
        self.assertFalse(self.uploads)
        with patch.object(self.plc._program, "compile", return_value=b"package new ST"):
            receipt = self.plc.apply_program(cell, self.changed, before)
        self.assertEqual(receipt.compensation["structured_text"], self.original)
        self.assertEqual({row.program_version for row in self.plc.read_control()}, {receipt.after_versions["M2"]})
        self.assertTrue(self.running)
        self.plc.compensate(receipt)
        self.assertEqual(self.uploads, [self.changed, self.original])
        self.assertEqual({row.program_version for row in self.plc.read_control()}, {before})

    def test_unrecognized_readback_preserves_project_for_reconciliation(self):
        self.corrupt = True
        before = self.plc.read_control()[0].program_version
        with patch.object(self.plc._program, "compile", return_value=b"package new ST"):
            with self.assertRaises(ReadBackMismatchError) as error:
                self.plc.apply_program("M1", self.changed, before)
        self.assertTrue(error.exception.recovery_required)
        self.assertNotEqual(self.plc.read_control()[0].program_version, before)
        self.assertEqual(self.uploads, [self.changed])

class TransportAndFactoryTests(unittest.TestCase):
    def test_http_transport_maps_protocol_and_connection_failures(self):
        transport = UrllibHttpTransport()
        for failure, status in ((HTTPError(ORIGIN, 403, "Forbidden", {}, None), 403), (URLError("offline"), None)):
            with patch.object(transport._opener, "open", side_effect=failure):
                with self.assertRaises(AdapterError) as error:
                    transport.request("GET", ORIGIN)
                self.assertEqual(error.exception.status, status)

    def test_factory_from_example_and_environment(self):
        config = tomllib.loads(Path("iuos.toml.example").read_text(encoding="utf-8"))
        http = MemoryHttp({("GET", PING): {"message": "pong"}})
        with patch.dict("os.environ", {"IUOS_ERPNEXT_API_KEY": "k", "IUOS_ERPNEXT_API_SECRET": "s"}):
            bundle = build_native_adapters(config, transport=http, modbus=MemoryModbus())
        self.assertIsInstance(bundle, AdapterBundle)
        self.assertTrue(bundle.order.health().ready)
        self.assertEqual(http.calls[0][2]["Authorization"], "token k:s")
        self.assertIsInstance(bundle.control, OpenPlcAdapter)
