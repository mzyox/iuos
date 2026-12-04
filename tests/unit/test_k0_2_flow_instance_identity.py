"""Flow visit identities survive solving, rolling history and independent certification."""

from copy import deepcopy
from dataclasses import replace
from unittest import TestCase

from iuos.adapters.southbound_fidelity import FidelityError, verify_input_fidelity
from iuos.domain import ExecutionRecord
from iuos.domain.instances import instance_fields, instance_key
from iuos.engine import CoverageError, plan_schedule, verify_plan
from tests.fakes.k0_snapshots import translate
from tests.fakes.k0_2_snapshots import twice_through_flow


class FlowInstanceIdentityTests(TestCase):
    def test_default_visits_on_two_units_in_one_order_are_distinct(self):
        graph = translate(twice_through_flow())
        plan = plan_schedule(graph)
        self.assertTrue(verify_plan(plan, graph).verified)
        keys = [instance_key(op) for op in plan.operations]
        self.assertEqual(len(set(keys)), 4)
        for op in plan.operations:
            self.assertEqual(op.operation_instance_id, op.operation_id)
            self.assertTrue(op.operation_instance_id.endswith("/" + op.unit_id))

    def test_explicit_visits_preserve_current_and_historical_versions(self):
        view = twice_through_flow()
        unit = view["units"][0]
        unit["route_version"] = "current"
        unit["operation_instances"] = [dict(operation_id=stage, operation_instance_id=f"visit-{i}")
                                       for i, stage in enumerate(unit["route"])]
        graph = translate(view)
        plan = plan_schedule(graph)
        self.assertTrue(verify_plan(plan, graph).verified)
        first = next(op for op in plan.operations if op.operation_instance_id == "visit-0")
        self.assertEqual((first.operation_id, first.unit_id, first.visit_index, first.route_version),
                         (unit["route"][0], unit["unit_id"], 1, "current"))
        fields = instance_fields(first)
        fields["route_version"] = "as-built"
        actual = ExecutionRecord("reported", first.order_id, first.operation_id, "running",
                                 starts_at=first.starts_at, ends_at=first.ends_at, actual_starts_at=first.starts_at,
                                 resource_id=first.resource_ids[0], **fields)
        live = replace(graph, executions={"reported": actual})
        rolled = plan_schedule(live, as_of=first.starts_at)
        versions = {op.operation_instance_id: op.route_version for op in rolled.operations}
        self.assertEqual((versions["visit-0"], versions["visit-1"]), ("as-built", "current"))
        self.assertTrue(verify_plan(rolled, live).verified)
        wrong = tuple(replace(op, route_version="current") if op.operation_instance_id == "visit-0" else op
                      for op in rolled.operations)
        self.assertFalse(verify_plan(replace(rolled, operations=wrong), live).verified)

        flow = graph.planning.flow
        changed = replace(flow.units[0], operation_instances=())
        bad_graph = replace(graph, planning=replace(graph.planning, flow=replace(flow, units=(changed, *flow.units[1:]))))
        with self.assertRaises(FidelityError) as caught:
            verify_input_fidelity(view, bad_graph)
        self.assertTrue(caught.exception.missing_constraints)

    def test_duplicate_instance_ids_and_reentrant_routes_fail_closed(self):
        source = twice_through_flow()
        plan = plan_schedule(translate(source))
        duplicate = deepcopy(source)
        for u in duplicate["units"]:
            u["operation_instances"] = [dict(operation_id=stage, operation_instance_id=stage) for stage in u["route"]]
        reentrant = deepcopy(source)
        unit = reentrant["units"][0]
        unit["route"].append(unit["route"][0])
        for view, invariant in ((duplicate, "ambiguous_operation_instance"), (reentrant, "flow_reentry")):
            graph = translate(view)
            self.assertEqual(graph.source_constraints_digest, graph.normalized_constraints_digest)
            with self.subTest(invariant=invariant), self.assertRaises(CoverageError) as caught:
                plan_schedule(graph)
            self.assertIn(invariant, caught.exception.unsupported)
            self.assertFalse(verify_plan(plan, graph).verified)
