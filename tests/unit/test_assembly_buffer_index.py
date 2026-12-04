"""The assembly model should inspect a route once even on a long chain of buffers."""

from unittest import TestCase
from unittest.mock import patch

from iuos.engine import plan_schedule, verify_plan
from iuos.engine import _assembly_solver
from scripts.bench_kernel_cases import make_case


class AssemblyBufferIndexTests(TestCase):
    def test_candidate_discovery_does_not_rescan_routes_for_every_buffer(self):
        graph, baseline, _ = make_case(100, 101)
        self.assertGreater(len(graph.buffers), 3)
        scans = []

        class Routes(dict):
            def items(self):
                scans.append(len(self))
                return super().items()

        build = _assembly_solver.add_assembly_buffers

        def count_scans(schedule, edges, routes):
            return build(schedule, edges, Routes(routes))

        with patch.object(_assembly_solver, "add_assembly_buffers", count_scans):
            plan = plan_schedule(graph, baseline_plan=baseline, objective="reschedule_stable",
                                 approval_lead_seconds=0, freeze_horizon_s=900, allow_tardiness=True)
        self.assertTrue(verify_plan(plan, graph, baseline_plan=baseline).verified)
        self.assertEqual(len(plan.operations), 100)
        self.assertEqual(len(scans), 1)
