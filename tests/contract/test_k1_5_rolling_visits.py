"""Approval, native APS/MES adapter writes and southbound read-back retain every inspection."""

from dataclasses import replace
from unittest import TestCase

from iuos.adapters.erpnext_dispatch import ERPNextDispatchAdapter
from iuos.adapters.frepple_aps import FreppleApsAdapter
from iuos.adapters.http_client import AdapterError
from iuos.domain import ExecutionRecord
from iuos.engine import plan_schedule
from iuos.engine.saga import _change_records
from tests.fakes.coverage_cases import JOB, checked_graph, stamp
from tests.fakes.frepple import make_frepple
from tests.helpers.rework_cases import rework_view
from tests.helpers.visit_persistence import exercise_rolling_visits, persistence_view
from tests.unit.test_erpnext_dispatch import DispatchHttp, PLANT


class RollingVisitContract(TestCase):
    def test_a_remaining_route_write_carries_its_started_mes_and_aps_history(self):
        view = rework_view(JOB, rolling=True)
        graph = checked_graph(view)
        full = plan_schedule(graph, as_of=stamp(view, 7), approval_lead_seconds=0)
        self.assertTrue(full.feasible)
        bookings, _ = _change_records(full, graph)
        graph = replace(graph, schedules={r.allocation_id: r for r in bookings})
        remaining = replace(full, operations=tuple(r for r in full.operations if r.operation_id == "trim"))
        saved, facts = _change_records(remaining, graph)
        self.assertCountEqual(saved, bookings)
        self.assertTrue(set(graph.executions).issubset(r.execution_id for r in facts))

    def test_erp_rejects_a_new_execution_id_for_an_already_reported_physical_visit(self):
        transport = DispatchHttp()
        mes = ERPNextDispatchAdapter("http://erp.test", plant_namespace=PLANT, transport=transport)
        record = ExecutionRecord("first", "SO-01", "inspect", "scheduled", resource_id="station",
                                 operation_instance_id="inspection-1", unit_id="U", route_version="original",
                                 starts_at="2026-12-03T00:00:00Z", ends_at="2026-12-03T00:00:10Z")
        mes.write_executions([record], mes.read_versions(["SO-01"]))
        doc, = transport.rows.values()
        transport.touch(doc, state="running", actual_starts_at=record.starts_at)
        before = mes.read_executions()
        with self.assertRaises(AdapterError):
            mes.write_executions([replace(record, execution_id="other-id")], mes.read_versions(["SO-01"]))
        self.assertEqual(before, mes.read_executions())

    def test_started_and_finished_visits_survive_a_second_approval(self):
        erp = DispatchHttp()
        aps, _ = make_frepple({})
        view = persistence_view("ORD-A", PLANT)

        def ports():
            return (FreppleApsAdapter(aps.base_url, transport=aps.transport, plant_timezone="Asia/Shanghai"),
                    ERPNextDispatchAdapter("http://erp.test", plant_namespace=PLANT, transport=erp))

        def report(row, action, when):
            doc, = [v for v in erp.rows.values() if v["execution_id"] == row.execution_id]
            if action == "start":
                erp.touch(doc, state="running", actual_starts_at=when)
            else:
                erp.touch(doc, state="completed", actual_ends_at=when, completed_quantity=1)

        exercise_rolling_visits(self, view, ports, report)
