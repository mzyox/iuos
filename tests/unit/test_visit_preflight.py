"""Old ERP schemas must reject explicit visits before any APS mutation."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from iuos.adapters.erpnext_dispatch import ERPNextDispatchAdapter
from iuos.adapters.frepple_aps import FreppleApsAdapter
from iuos.adapters.http_client import AdapterError
from iuos.adapters.southbound_records import outgoing
from iuos.domain import SagaStatus
from iuos.engine import SagaWalStore, plan_schedule, verify_plan
from iuos.engine.saga import _change_records, execute_saga
from iuos.ports import AdapterBundle
from southbound_bridge.approved import _ports
from southbound_bridge.ledger import Conflict
from tests.fakes.coverage_cases import stamp
from tests.fakes.frepple import make_frepple
from tests.helpers.visit_persistence import native_cut, persistence_view
from tests.unit.test_k0_3_legacy_dispatch import LegacyDispatchHttp, PLANT


class VisitPreflightTests(TestCase):
    def setUp(self):
        self.peer = LegacyDispatchHttp()
        aps, _ = make_frepple({})
        self.aps = FreppleApsAdapter(aps.base_url, transport=aps.transport, plant_timezone="Asia/Shanghai")
        self.view = persistence_view("ORD-A", PLANT)
        self.graph = native_cut(self.view, self.ports())
        self.plan = plan_schedule(self.graph, approval_lead_seconds=0, as_of=stamp(self.view, 0))

    def ports(self):
        mes = ERPNextDispatchAdapter("http://erp.test", plant_namespace=PLANT, transport=self.peer)
        return AdapterBundle(None, None, self.aps, mes, None, None)

    def test_single_visit_requires_columns_only_for_non_default_identity_or_version(self):
        _, records = _change_records(self.plan, self.graph)
        ordinary = replace(records[0], operation_instance_id="", route_version="", visit_index=1)
        mes = self.ports().execution
        mes.validate_instances([ordinary])
        for advanced in (replace(ordinary, route_version="rev"), replace(ordinary, operation_instance_id="custom"),
                         replace(ordinary, visit_index=2)):
            with self.subTest(row=advanced), self.assertRaisesRegex(AdapterError, "schema"):
                mes.validate_instances([ordinary, advanced])
        mes.validate_instances([ordinary])

    def test_saga_rejects_before_aps_even_with_a_fresh_mes_adapter(self):
        cert = verify_plan(self.plan, self.graph)
        self.assertTrue(cert.verified, cert.violations)
        with TemporaryDirectory() as scratch:
            wal = SagaWalStore(Path(scratch) / "saga.db")
            result = execute_saga("test", "approval", self.plan, cert, self.graph, self.ports(), wal)
            self.assertEqual(wal.get_transaction("test"), result)
        self.assertEqual(result.status, SagaStatus.ROLLED_BACK)
        self.assertIn("schema", result.steps[1].error)
        self.assertEqual([method for method, *_ in self.aps.transport.calls if method != "GET"], [])
        self.assertFalse(self.peer.rows)

    def test_bridge_rejects_schedule_when_mes_cannot_represent_its_instances(self):
        allocations, _ = _change_records(self.plan, self.graph)
        payload = {"allocations": outgoing(allocations, self.view, "schedule")}
        body = dict(target="schedule", payload=payload, expected_revisions=self.plan.version_tokens)
        service = SimpleNamespace(source=SimpleNamespace(adapters=self.ports()))
        with self.assertRaisesRegex(Conflict, "schema") as rejected:
            _ports(service, body, self.view)
        self.assertEqual(rejected.exception.code, "UNSUPPORTED_CAPABILITY")
