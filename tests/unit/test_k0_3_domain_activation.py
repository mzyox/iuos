"""Raw and native coverage diagnostics identify the registered constraint domain."""

from copy import deepcopy
from dataclasses import replace
from unittest import TestCase

from iuos.adapters.erpnext_inventory import _material_visit
from iuos.engine import CoverageError, plan_schedule, verify_plan
from southbound_kit.mock_receiver.validation import validate
from tests.fakes.k0_snapshots import schedulable_view, translate


class DomainActivationTests(TestCase):
    def test_legacy_native_bom_reference_can_cross_the_protocol_boundary(self):
        v = schedulable_view("discrete_job_shop")
        graph = translate(v)
        process = next(iter(graph.processes.values()))
        op = _material_visit(process, process.operations[0].operation_id)
        validate("id", op)

    def test_diverging_unit_route_is_retained_and_rejected_in_both_entry_points(self):
        v = schedulable_view("discrete_job_shop")
        reference = plan_schedule(translate(v), approval_lead_seconds=0)
        v["orders"][0]["quantity"] = 2
        u = deepcopy(v["units"][0])
        u.update(unit_id="other", route=u["route"][1:])
        v["units"].append(u)
        graph = translate(v)
        self.assertEqual(graph.units[-1]["route"], tuple(u["route"]))
        with self.assertRaises(CoverageError) as error:
            plan_schedule(graph)
        self.assertIn("unit_routing", error.exception.unsupported)
        self.assertIn("unit_routing", str(verify_plan(reference, graph).violations))

    def test_native_duplicate_instance_and_rejected_bom_use_registered_domains(self):
        for model, domain in (("discrete_job_shop", "ambiguous_operation_instance"), ("flow_sequence", "bom_components")):
            v = schedulable_view(model)
            graph = translate(v)
            process = next(iter(graph.processes.values()))
            if model == "flow_sequence":
                process = replace(process, parameters={"component_requirements": [{"item": "part"}]})
            else:
                process = replace(process, operations=(*process.operations, process.operations[0]))
            with self.subTest(domain=domain), self.assertRaises(CoverageError) as error:
                plan_schedule(replace(graph, processes={process.process_id: process}))
            self.assertIn(domain, error.exception.unsupported)
