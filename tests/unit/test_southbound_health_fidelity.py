"""Resource state and clock policy must survive independent input conversion."""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from iuos.adapters.southbound_fidelity import FidelityError, verify_input_fidelity
from iuos.adapters.southbound_graph import graph_from_cut
from iuos.domain import OperationalState, ResourceDimension
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph, schedulable_view
from tests.fakes.twin_planning import view_for


class HealthFidelity(TestCase):
    def test_dropped_native_fault_is_rejected_before_planning(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = schedulable_view(model)
                view["resources"][0]["state"] = "fault"
                with patch("iuos.adapters.southbound_graph._state", return_value=OperationalState.IDLE):
                    with self.assertRaisesRegex(FidelityError, "state"):
                        checked_graph(view)

    def test_clock_policy_changes_digest_and_cannot_be_stripped(self):
        for model in (JOB, FLOW):
            view = schedulable_view(model)
            graph = checked_graph(view)
            view["plant"]["wall_clock_bound"] = True
            self.assertNotEqual(checked_graph(view).source_constraints_digest, graph.source_constraints_digest)
            with self.assertRaisesRegex(FidelityError, "wall_clock_bound"):
                verify_input_fidelity(view, graph)

    def test_resource_policy_and_effective_health_are_both_audited(self):
        view = schedulable_view(JOB)
        graph = checked_graph(view)
        rid, node = next(iter(graph.resources.items()))
        for change in (dict(telemetry_required=True), dict(dimension=ResourceDimension.HUMAN),
                       dict(state=OperationalState.STOPPED)):
            with self.subTest(change=change), self.assertRaises(FidelityError):
                verify_input_fidelity(view, replace(graph, resources={**graph.resources, rid: replace(node, **change)}))

    def test_telemetry_can_override_idle_but_cannot_be_omitted(self):
        view = view_for(JOB)
        row = view["telemetry"][0]
        row.update(state="fault")
        rid = row["resource_id"]
        view["resources"][0]["state"] = "idle"
        graph = graph_from_cut(view, 85, 10)
        self.assertEqual(graph.resources[rid].state, OperationalState.STOPPED)
        with self.assertRaises(FidelityError):
            verify_input_fidelity(view, replace(graph, telemetry=graph.telemetry[1:]))
