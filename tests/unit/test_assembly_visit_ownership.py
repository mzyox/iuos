"""A parent can perform its own visit at a station also used by a bound child."""

from unittest import TestCase
from unittest.mock import patch

from iuos.engine import verify_plan
from iuos.engine._assembly_inputs import active_routes
from iuos.engine._flow_rules import verify_flow_rules
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph
from tests.helpers.marriage_cases import marriage_view
from tests.unit.test_k1_4_assembly_marriage import candidate, replay


def shared_stage(model, *, before=False, explicit=True):
    view = marriage_view(model)
    parent = view["units"][-1]
    parent["attributes"]["battery"] = "standard"
    parent["route"] = ["battery", "marriage"] if before else ["marriage", "battery"]
    if before:
        view["processes"]["operations"][-1]["predecessor_ids"] = ["battery"]
    if explicit:
        parent["operation_instances"] = [
            dict(operation_id=op, unit_id="VIN", operation_instance_id=op + "/VIN", visit_index=1, route_version="r1")
            for op in parent["route"]]
    return view


class VisitOwnershipTests(TestCase):
    def test_marriage_predecessor_cannot_resolve_to_a_later_parent_visit(self):
        for model in (JOB, FLOW):
            for explicit in (True, False):
                with self.subTest(model=model, explicit=explicit):
                    view = shared_stage(model, explicit=explicit)
                    view["processes"]["operations"][-1]["predecessor_ids"] = ["battery"]
                    for row in view["units"][-1].get("operation_instances", ()):
                        row["operation_instance_id"] = "VIN-" + row["operation_id"]
                    graph = checked_graph(view)
                    plan = candidate(graph)
                    self.assertTrue(verify_plan(plan, graph).verified)
                    track = replay(view, plan)
                    self.assertEqual({r["operation_instance_id"]: r["end_s"] for r in track["operations"]},
                                     {op.operation_instance_id: op.end_s for op in plan.operations})
                    self.assertEqual(plan.makespan_s, 8)

    def test_parent_visits_and_legacy_child_alias(self):
        for model in (JOB, FLOW):
            for before in (True, False):
                for explicit in (True, False):
                    with self.subTest(model=model, before=before, explicit=explicit):
                        view = shared_stage(model, before=before, explicit=explicit)
                        graph = checked_graph(view)
                        plan = candidate(graph)
                        self.assertTrue(plan.feasible, plan.infeasibility_explanation)
                        expected = {"battery/battery-01", "chassis/chassis-01", "marriage/VIN"}
                        if explicit or not before:
                            expected.add("battery/VIN")
                        rows = {op.operation_instance_id: op for op in plan.operations}
                        self.assertEqual(set(rows), expected)
                        if not before:
                            self.assertGreaterEqual(rows["battery/VIN"].start_s, rows["marriage/VIN"].end_s)
                        cert = verify_plan(plan, graph)
                        self.assertTrue(cert.verified, cert.violations)
                        track = replay(view, plan)
                        self.assertEqual({row["operation_instance_id"] for row in track["operations"]}, expected)

    def test_independent_checks_reject_solver_omission(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                graph = checked_graph(shared_stage(model))
                routes = active_routes(graph)
                routes["VIN"] = routes["VIN"][:1]
                with patch("iuos.engine._assembly_solver.active_routes", return_value=routes):
                    plan = candidate(graph)
                self.assertTrue(plan.feasible)
                self.assertFalse(verify_plan(plan, graph).verified)
                if model == FLOW:
                    report = verify_flow_rules(graph.planning.flow.to_model(), plan.flow_result)
                    self.assertIn("missing or isolated visit", str(report["violations"]))
