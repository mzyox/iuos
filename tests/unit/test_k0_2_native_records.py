"""Native persistence retains separate visits to the same operation definition."""

from copy import deepcopy
from dataclasses import replace
from unittest import TestCase

from iuos.adapters.erpnext_dispatch import ERPNextDispatchAdapter
from iuos.adapters.frepple_aps import FreppleApsAdapter
from iuos.domain import ExecutionRecord, ScheduleAllocation
from tests.unit.test_audit_bug_fixes import _make_frepple
from tests.unit.test_erpnext_dispatch import DispatchHttp, PLANT


class NativeVisitRecords(TestCase):
    def test_shared_process_definition_keeps_each_order_bound_to_its_own_visits(self):
        from iuos.engine import plan_schedule, verify_plan
        from tests.fakes.k0_2_snapshots import repeated_inspection
        from tests.fakes.k0_snapshots import translate

        view = repeated_inspection()
        order = {**view["orders"][0], "order_id": "SO-02"}
        unit = deepcopy(view["units"][0])
        unit.update(unit_id="V", order_id=order["order_id"])
        for binding in unit["operation_instances"]:
            binding["operation_instance_id"] = "V-" + binding["operation_instance_id"]
        view["orders"].append(order)
        view["units"].append(unit)
        graph = translate(view)
        self.assertEqual({r.process_id for r in graph.orders.values()}, {"repair-route"})
        plan = plan_schedule(graph, approval_lead_seconds=0)
        self.assertTrue(plan.feasible)
        self.assertTrue(verify_plan(plan, graph).verified)
        for u in view["units"]:
            visits = [op for op in plan.operations if op.order_id == u["order_id"]]
            self.assertEqual({op.unit_id for op in visits}, {u["unit_id"]})
            self.assertCountEqual([op.operation_instance_id for op in visits],
                                  [b["operation_instance_id"] for b in u["operation_instances"]])

    def test_erp_preserves_a_completed_visit_and_reads_back_a_second_visit(self):
        transport = DispatchHttp()
        mes = ERPNextDispatchAdapter("http://local", plant_namespace=PLANT, transport=transport)
        first = ExecutionRecord("fact-1", "SO-01", "inspect", "scheduled", resource_id="M",
                                starts_at="2026-01-01T00:00:00+00:00", ends_at="2026-01-01T00:02:00+00:00",
                                operation_instance_id="visit-a", unit_id="U", route_version="drawing-1")
        mes.write_executions([first], mes.read_versions(["SO-01"]))
        saved, = transport.rows.values()
        transport.touch(saved, state="completed", completed_quantity=1, actual_starts_at=first.starts_at,
                        actual_ends_at=first.ends_at)
        history = saved.copy()
        second = replace(first, execution_id="fact-2", operation_instance_id="visit-b", visit_index=2,
                         route_version="drawing-2")
        mes.write_executions([second], mes.read_versions(["SO-01"]))
        self.assertEqual(history, saved)
        old, new = sorted(mes.read_executions(), key=lambda row: row.visit_index)
        self.assertEqual((old.operation_instance_id, old.route_version, old.state), ("visit-a", "drawing-1", "completed"))
        self.assertEqual(new, second)

    def test_frepple_roundtrips_two_instance_keys_on_one_native_operation(self):
        rows = {}
        aps, _ = _make_frepple(rows)
        self.assertIsInstance(aps, FreppleApsAdapter)
        first = ScheduleAllocation("r1", "ORD-A", "inspect", ("M",), "2026-12-03T08:00:00+00:00",
                                   "2026-12-03T08:02:00+00:00", 0, 2, operation_instance_id="pass-a",
                                   unit_id="U", route_version="drawing-1")
        second = replace(first, allocation_id="r2", operation_instance_id="pass-b", visit_index=2)
        aps.write_allocations([first, second], aps.read_versions(["ORD-A"]))
        self.assertCountEqual(aps.read_allocations(["ORD-A"]), [first, second])
        self.assertEqual({r["operation"] for r in rows.values()}, {"inspect"})
