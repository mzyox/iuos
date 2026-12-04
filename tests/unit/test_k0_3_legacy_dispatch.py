"""Pre-migration ERPNext sites can still dispatch an ordinary single visit."""

from dataclasses import replace
import json
from unittest import TestCase
from urllib.parse import parse_qs, unquote, urlsplit

from iuos.adapters.erpnext_dispatch import DOCTYPE, ERPNextDispatchAdapter
from iuos.adapters.http_client import AdapterError
from iuos.domain import ExecutionRecord
from tests.unit.test_erpnext_dispatch import DispatchHttp, PLANT


class LegacyDispatchHttp(DispatchHttp):
    visit_columns = {"operation_instance_id", "visit_index", "route_version"}

    def request(self, method, url, headers=None, json_body=None, timeout=10):
        path = unquote(urlsplit(url).path)
        if path == "/api/resource/DocType/" + DOCTYPE:
            return self.reply({"data": {"fields": [{"fieldname": "unit_id"}]}})
        if path == "/api/resource/" + DOCTYPE:
            if method == "GET" and self.visit_columns.intersection(json.loads(parse_qs(urlsplit(url).query)["fields"][0])):
                return self.reply({}, 417)
            if method == "POST" and self.visit_columns.intersection(json_body):
                raise AssertionError("Unsupported dispatch columns sent to the native site")
        return super().request(method, url, headers, json_body, timeout)


class LegacyDispatchTests(TestCase):
    def test_plain_visit_roundtrips_and_compensates_on_unmigrated_site(self):
        peer = LegacyDispatchHttp()
        port = ERPNextDispatchAdapter("http://fixture", plant_namespace=PLANT, transport=peer)
        row = ExecutionRecord("r1", "SO-01", "inspection", "scheduled", resource_id="machine",
                              starts_at="2026-01-01T01:00:00Z", ends_at="2026-01-01T01:02:00Z")
        receipt = port.write_executions([row], port.read_versions(["SO-01"]))
        self.assertEqual(port.read_executions(), (row,))
        port.compensate(receipt)
        self.assertFalse(peer.rows)
        for advanced in (replace(row, visit_index=2), replace(row, operation_instance_id="custom"),
                         replace(row, route_version="v2")):
            with self.subTest(advanced=advanced), self.assertRaisesRegex(AdapterError, "schema"):
                port.write_executions([advanced], port.read_versions(["SO-01"]))
            self.assertFalse(peer.rows)
