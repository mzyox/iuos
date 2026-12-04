"""Opt-in coverage never relaxes the frozen v1 matrix or mismatched physical inputs."""
from dataclasses import replace
from unittest import TestCase

from iuos.adapters.southbound_fidelity import verify_input_fidelity, FidelityError
from iuos.adapters.southbound_graph import graph_from_cut
from iuos.domain.constraint_coverage import EXPLICIT_REJECT, SUPPORTED
from iuos.domain.strategy_coverage import coverage_for, COVERAGE_DISCRETE, DISCRETE_EXTENSIONS
from iuos.engine.solver import CoverageError, plan_schedule
from tests.fakes.discrete_fixture import cycle_cut, intake_cut, setup_cut, discrete_graph


class DiscreteAdmission(TestCase):
    def test_each_limited_extension_exposes_its_scope(self):
        matrix = coverage_for(COVERAGE_DISCRETE, "discrete_job_shop")
        self.assertEqual({k for k, row in matrix.items() if row.admission_scope}, DISCRETE_EXTENSIONS)
        self.assertEqual(len({matrix[k].admission_scope for k in DISCRETE_EXTENSIONS}), 3)
        self.assertFalse(any(row.admission_scope for row in coverage_for("k0.v1", "discrete_job_shop").values()))

    def test_exact_legacy_rejection_delta(self):
        old = coverage_for("k0.v1", "discrete_job_shop")
        current = coverage_for(COVERAGE_DISCRETE, "discrete_job_shop")
        refused = {k for k in old if old[k].solver == EXPLICIT_REJECT}
        self.assertEqual(len(refused), 11)
        self.assertEqual({k for k in refused if current[k].solver == SUPPORTED}, DISCRETE_EXTENSIONS)
        for name, factory in (("sequence_setup", setup_cut), ("buffer_intake_window", intake_cut),
                              ("resource_cycle_s", cycle_cut)):
            view = factory()
            graph = discrete_graph(view)
            self.assertEqual(graph.constraint_coverage_version, COVERAGE_DISCRETE)
            self.assertEqual(graph.unsupported_constraints, {})
            view.update(protocol_version="1.0", schema_version="1.0")
            with self.assertRaises(CoverageError) as error:
                plan_schedule(graph_from_cut(view, 78, 10))
            self.assertIn(name, error.exception.unsupported)

    def test_eight_explicit_rejections_have_object_ids(self):
        for kind in ("buffer_resequence_policy", "buffer_soak_rack", "unit_routing", "run_length_bounds",
                     "sliding_window_caps", "unmapped_unit_position", "unknown_parameter", "ambiguous_operation_instance"):
            with self.subTest(kind=kind):
                view = intake_cut()
                buf, proc, unit = view["buffers"][0], view["processes"], view["units"][0]
                if kind.startswith("buffer_"):
                    buf["kind"] = "multi_lane" if kind == "buffer_resequence_policy" else "soak_rack"
                elif kind == "run_length_bounds":
                    proc[kind] = {"machine-form": dict(minimum=2, maximum=2)}
                elif kind == "sliding_window_caps":
                    proc[kind] = [dict(option="paint", window=1, limit=0)]
                elif kind == "unknown_parameter":
                    proc["operations"][0]["parameters"]["unsupported_parameter"] = 19
                elif kind == "unmapped_unit_position":
                    unit.update(current_position=dict(kind="station", ref_id="machine-form", lane_id=None,
                                                      position_index=None))
                graph = graph_from_cut(view, 78, 10)
                if kind == "unit_routing":
                    graph = replace(graph, units=(*graph.units, dict(unit, unit_id="diverted", route=["finish"])))
                elif kind == "ambiguous_operation_instance":
                    key, process = next(iter(graph.processes.items()))
                    repeated = replace(process, operations=(*process.operations, process.operations[0]))
                    graph = replace(graph, processes={**graph.processes, key: repeated})
                with self.assertRaises(CoverageError) as error:
                    plan_schedule(graph)
                self.assertTrue(error.exception.unsupported.get(kind), error.exception.unsupported)

    def test_no_implicit_primary_or_setup_or_unknown_buffer_endpoints(self):
        for factory, key, edit in (
            (cycle_cut, "resource_cycle_s", lambda v: v["resources"][-1].update(dimension="equipment")),
            (cycle_cut, "resource_cycle_s", lambda v: v["processes"]["operations"][0]["parameters"]
             ["resource_cycle_s"].pop("fast-form")),
            (setup_cut, "sequence_setup", lambda v: v["resources"][0].update(capacity=2)),
            (setup_cut, "sequence_setup", lambda v: v["processes"]["sequence_setup"]["form"]["red"].pop("blue")),
            (intake_cut, "buffer_intake_window", lambda v: v["buffers"][0].update(intake_limit=0)),
        ):
            with self.subTest(key=key):
                view = factory()
                edit(view)
                with self.assertRaises(CoverageError) as err:
                    plan_schedule(graph_from_cut(view, 78, 10))
                self.assertIn(key, err.exception.unsupported)

    def test_meter_prices_are_bound_by_fidelity(self):
        view = cycle_cut()
        graph = discrete_graph(view)
        for field in ("power_kw", "cycle_cost"):
            machine = graph.resources["fast-form"]
            fault = replace(machine, metrics={**machine.metrics, field: 1000})
            with self.assertRaises(FidelityError) as error:
                verify_input_fidelity(view, replace(graph, resources={**graph.resources, "fast-form": fault}),
                                      max_spindle_temp_c=78)
            self.assertIn(field, error.exception.missing_constraints[0]["path"])
