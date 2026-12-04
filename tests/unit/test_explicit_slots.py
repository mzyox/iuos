"""Independent behavioral probes for explicit slots on a one-stage flow line."""

from dataclasses import replace
import json
from unittest import TestCase

from iuos.domain import canonical_json
from iuos.domain.plan_identity import candidate_id, plan_digest
from iuos.engine.solver import plan_schedule
from iuos.engine.verifier import verify_plan
from tests.fakes.slot_fixture import slot_graph


def forged_slot(plan, new_slot):
    """Rewrite both candidate projections and recompute the ID to exercise physical checks."""
    first, *others = plan.operations
    raw = json.loads(canonical_json(plan.flow_result))
    rows = raw["stages"][first.resource_ids[0]]
    row, = (r for r in rows if r["operation_instance_id"] == first.operation_instance_id)
    row["slot_id"] = new_slot
    edited = replace(plan, operations=(replace(first, slot_id=new_slot), *others), flow_result=raw)
    return replace(edited, plan_id=candidate_id(edited))


class ExplicitSlotTests(TestCase):
    def test_strict_snapshot_retains_one_parent_and_two_physical_slots(self):
        graph = slot_graph()
        self.assertEqual(list(graph.resources), ["machine-form"])
        self.assertEqual(set(graph.planning.flow.lines), {"machine-form"})
        self.assertEqual(graph.resources["machine-form"].capacity, 2)
        self.assertEqual(graph.resources["machine-form"].shift_quota, 2)
        self.assertEqual({r.slot_id for r in graph.topology.slots}, {"A", "B"})
        self.assertEqual(graph.source_constraints_digest, graph.normalized_constraints_digest)

    def test_parallel_processing_at_the_same_second_is_certified_and_read_only(self):
        graph = slot_graph()
        plan = plan_schedule(graph)
        self.assertTrue(plan.feasible, plan.status)
        self.assertEqual(plan.makespan_s, 60)
        self.assertEqual(len(plan.operations), 2)
        self.assertEqual({op.slot_id for op in plan.operations}, {"A", "B"})
        self.assertEqual({op.resource_ids for op in plan.operations}, {("machine-form",)})
        self.assertEqual({(op.start_s, op.end_s) for op in plan.operations}, {(0, 60)})
        expected = {tuple(visit[k] for k in ("operation_id", "operation_instance_id", "unit_id",
                                             "route_version", "visit_index"))
                    for unit in graph.units for visit in unit["operation_instances"]}
        self.assertEqual({(op.operation_id, op.operation_instance_id, op.unit_id, op.route_version, op.visit_index)
                          for op in plan.operations}, expected)
        self.assertEqual(set(plan.flow_result["stages"]), {"machine-form"})
        self.assertEqual({(r["operation_instance_id"], r["slot_id"]) for r in plan.flow_result["stages"]["machine-form"]},
                         {(op.operation_instance_id, op.slot_id) for op in plan.operations})
        self.assertFalse(plan.dispatch_executable)
        cert = verify_plan(plan, graph)
        self.assertTrue(cert.verified, cert.violations)
        self.assertEqual(cert.constraint_coverage_version, graph.constraint_coverage_version)
        self.assertEqual(cert.plan_digest, plan_digest(plan))

    def test_quota_one_is_not_multiplied_by_two_slots(self):
        graph = slot_graph(quota=1)
        plan = plan_schedule(graph)
        self.assertFalse(plan.feasible)
        self.assertEqual(plan.status, "INFEASIBLE")
        self.assertEqual(plan.operations, ())

    def test_whole_parent_outage_blocks_both_slots(self):
        graph = slot_graph()
        outage = dict(resource_id="machine-form", starts_at=graph.planning.shift_started_at,
                      ends_at=next(iter(graph.orders.values())).due_at, reason="maintenance")
        plan = plan_schedule(graph, ad_hoc_unavailable_windows=[outage])
        self.assertEqual(plan.status, "INFEASIBLE")
        self.assertFalse(plan.feasible)

    def test_valid_parent_cannot_hide_same_slot_collision_or_a_foreign_slot(self):
        graph = slot_graph()
        plan = plan_schedule(graph)
        self.assertTrue(verify_plan(plan, graph).verified)
        for slot in (plan.operations[1].slot_id, "unknown", ""):
            with self.subTest(slot=slot):
                altered = forged_slot(plan, slot)
                self.assertNotEqual(plan_digest(plan), plan_digest(altered))
                cert = verify_plan(altered, graph)
                self.assertFalse(cert.verified)
                self.assertTrue(cert.violations)
