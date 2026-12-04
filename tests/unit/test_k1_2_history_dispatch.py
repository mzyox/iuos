"""Regression for archived work in order-scoped APS replacements and physical control dispatch."""
from dataclasses import replace
from unittest import TestCase

from iuos.domain import ExecutionRecord, ScheduleAllocation
from iuos.engine import plan_schedule
from iuos.engine.saga import _change_records
from iuos.engine.st_codegen import control_operations
from tests.fakes.coverage_cases import checked_graph, JOB, FLOW
from tests.helpers.isolation_cases import isolation_view


class HistoryDispatch(TestCase):
    def facts(self, model):
        graph = checked_graph(isolation_view(model))
        plan = plan_schedule(graph)
        self.assertTrue(plan.feasible)
        template = next(op for op in plan.operations if op.operation_id.split("/")[0]=="form")
        archived = replace(template, unit_id="quarantined", operation_id="form", operation_instance_id="form/quarantined",
                           resource_ids=("machine-form",))
        fields = dict(unit_id=archived.unit_id, operation_instance_id=archived.operation_instance_id)
        execution = ExecutionRecord("original", archived.order_id, "form", "running", resource_id="machine-form",
                                    starts_at=archived.starts_at, ends_at=archived.ends_at,
                                    actual_starts_at=archived.starts_at, **fields)
        allocation = ScheduleAllocation("original-aps", archived.order_id, "form", ("machine-form",), archived.starts_at,
                                        archived.ends_at, archived.start_min, archived.end_min, quantity=1, **fields)
        return graph, plan, archived, execution, allocation

    def test_planning_only_the_replacement_keeps_existing_locked_rows_by_value(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                graph, plan, _, execution, allocation = self.facts(model)
                graph = replace(graph, executions={"original":execution}, schedules={"original-aps":allocation})
                aps, mes = _change_records(plan, graph)
                self.assertIn(allocation, aps)
                self.assertIn(execution, mes)

    def test_archived_running_visit_cannot_start_a_cycle_or_create_an_aps_allocation(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                graph, plan, archived, execution, _ = self.facts(model)
                graph = replace(graph, executions={"original":execution}, schedules={})
                plan = replace(plan, operations=(*plan.operations, archived))
                self.assertNotIn(archived, control_operations(plan, graph))
                aps, mes = _change_records(plan, graph)
                self.assertFalse(any(a.unit_id == "quarantined" for a in aps))
                self.assertIn(execution, mes)
