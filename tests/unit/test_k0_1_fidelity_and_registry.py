"""K0.1 snapshot fidelity, coverage refusal and scheduling contract regressions."""

from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from iuos.adapters import southbound_graph
from iuos.adapters.southbound_fidelity import FidelityError, verify_input_fidelity
from iuos.domain.constraint_coverage import CONSTRAINT_COVERAGE, CONSTRAINT_COVERAGE_VERSION, STAGES
from iuos.engine import ApprovalCoordinator, CoverageError, SagaWalStore, plan_schedule, verify_plan
from iuos.engine.solver import cp_model
from iuos.ring0 import RustRing0Bridge
from southbound_kit.mock_receiver.topology import validate_topology
from southbound_kit.mock_receiver.validation import validate
from tests.fakes.automotive_emitter.model import example
from tests.fakes.industrial import build_fake_bundle
from tests.fakes.k0_snapshots import locked_view, schedulable_view, translate, utc_string
from tests.unit.test_planning_contract import ROOT, simple


MODELS = ("discrete_job_shop", "flow_sequence")


class InputFidelityTests(TestCase):
    def assert_loss(self, view, graph, field):
        with self.assertRaises(FidelityError) as failure:
            verify_input_fidelity(view, graph)
        self.assertTrue(failure.exception.missing_constraints)
        self.assertIn(field, str(failure.exception.missing_constraints))

    def test_graph_from_cut_detects_translator_dropping_one_operation_parameter(self):
        for fixture in ("assembly", "automotive"):
            with self.subTest(fixture=fixture):
                view = example(fixture)
                raw_op = view["processes"]["operations"][-1]
                raw_op["parameters"]["max_wait_s"] = 40
                validate("snapshot", view)
                validate_topology(view)
                clean = translate(view)
                self.assertEqual(clean.source_constraints_digest, clean.normalized_constraints_digest)
                self.assertEqual(clean.missing_constraints, ())
                processes = {}
                for key, process in clean.processes.items():
                    ops = tuple(replace(op, parameters={k: v for k, v in op.parameters.items() if k != "max_wait_s"})
                                for op in process.operations)
                    processes[key] = replace(process, operations=ops)
                self.assert_loss(view, replace(clean, processes=processes), "max_wait_s")
                with patch.object(southbound_graph, "work", return_value=(clean.orders, processes)):
                    with self.assertRaises(FidelityError) as exc:
                        translate(view)
                self.assertIn("max_wait_s", str(exc.exception.missing_constraints))

    def test_loss_of_material_timing_intake_and_assembly_binding(self):
        for fixture in ("assembly", "automotive"):
            with self.subTest(fixture=fixture):
                view = example(fixture)
                view["materials"]["requirements"][0]["consume_at"] = "end"
                view["buffers"][0].update(intake_window_s=60, intake_limit=2)
                graph = translate(view)
                req, *rest = graph.material_requirements
                requirements = ({**req, "consume_at": "start"}, *rest)
                self.assert_loss(view, replace(graph, material_requirements=requirements), "consume_at")
                buffer, *others = graph.buffers
                buffers = ({k: v for k, v in buffer.items() if k != "intake_limit"}, *others)
                self.assert_loss(view, replace(graph, buffers=buffers), "intake_limit")
                if fixture == "assembly":
                    self.assert_loss(view, replace(graph, assemblies=()), "PACK-01")

    def test_solver_projection_cannot_disagree_with_retained_descriptors(self):
        view = example("assembly")
        graph = translate(view)
        stock = graph.planning.time_phased_materials
        first, *others = stock.requirements
        broken_stock = replace(stock, requirements=(replace(first, quantity=first.quantity + 1), *others))
        broken = replace(graph, planning=replace(graph.planning, time_phased_materials=broken_stock))
        with self.assertRaises(FidelityError) as exc:
            verify_input_fidelity(view, broken)
        self.assertTrue(exc.exception.missing_constraints)

        view = example("automotive")
        view["buffers"][0].update(intake_window_s=60, intake_limit=2)
        graph = translate(view)
        flow = graph.planning.flow
        zones = dict(flow.inter_stage_buffers)
        key = view["buffers"][0]["buffer_id"]
        zones[key] = replace(zones[key], intake_limit=1)
        broken = replace(graph, planning=replace(graph.planning, flow=replace(flow, inter_stage_buffers=zones)))
        self.assert_loss(view, broken, "intake_limit")
        order, *rest = flow.orders
        changed = replace(flow, orders=({**order, "due_s": order["due_s"] + 1}, *rest))
        self.assert_loss(view, replace(graph, planning=replace(graph.planning, flow=changed)), "due_s")

    def test_tampering_a_reservation_or_execution_lock_is_a_fidelity_error(self):
        for fixture in ("assembly", "automotive"):
            with self.subTest(fixture=fixture):
                view = locked_view(fixture)
                validate("snapshot", view)
                validate_topology(view)
                graph = translate(view)
                allocation, = graph.schedules.values()
                shortened = replace(allocation, ends_at=allocation.starts_at)
                self.assert_loss(view, replace(graph, schedules={allocation.allocation_id: shortened}), "ends_at")
                record, = graph.executions.values()
                for changed, field in ((replace(record, state="scheduled"), "state"),
                                       (replace(record, actual_starts_at=record.ends_at), "actual_starts_at")):
                    self.assert_loss(view, replace(graph, executions={record.execution_id: changed}), field)

    def test_equivalent_offsets_record_order_and_object_key_order(self):
        for fixture in ("assembly", "automotive"):
            with self.subTest(fixture=fixture):
                view = example(fixture)
                anchor = view["plant"]["shift_start"]
                supply = view["materials"]["supplies"][0]
                view["resources"][0]["unavailable_windows"] = [[anchor, "2026-12-03T08:11:00+08:00"]]
                view["processes"]["operations"][0]["parameters"]["probe"] = {"values": [1, 2], "flag": False}
                alt = deepcopy(view)
                alt["plant"]["shift_start"] = utc_string(anchor)
                alt["materials"]["supplies"][0]["available_at"] = utc_string(supply["available_at"])
                window, = alt["resources"][0]["unavailable_windows"]
                alt["resources"][0]["unavailable_windows"] = [[utc_string(t) for t in window]]
                ops = alt["processes"]["operations"]
                ops[0]["parameters"]["probe"] = {"flag": False, "values": [1, 2]}
                ops.reverse()
                for key in ("resources", "units", "buffers"):
                    alt[key].reverse()
                first, second = translate(view), translate(alt)
                self.assertTrue(first.source_constraints_digest)
                self.assertEqual(first.source_constraints_digest, second.source_constraints_digest)
                for graph in (first, second):
                    self.assertEqual(graph.source_constraints_digest, graph.normalized_constraints_digest)
                    self.assertEqual(graph.missing_constraints, ())
                ops[-1]["parameters"]["probe"]["values"].reverse()
                self.assertNotEqual(translate(alt).source_constraints_digest, first.source_constraints_digest)


class ConstraintCoverageTests(TestCase):
    def test_registry_is_immutable_and_declares_each_stage_and_domain(self):
        required = set("""
            resource_assignment resource_non_overlap unavailable_windows precedence min_lag max_wait_s finite_buffer
            buffer_intake_window buffer_resequence_policy buffer_soak_rack time_phased_material material_consume_at_end
            multi_warehouse_overlap earmarked_supply execution_locks hard_deadline soft_deadline operation_dag unit_routing
            sequence_setup run_length_bounds sliding_window_caps resource_cycle_s unit_hold_scrapped unit_rework_repair subassembly_routing
            assembly_kitting component_shortage unknown_parameter
        """.split())
        stages = {"southbound_protocol", "semantic_graph_ir", "discrete_cp_sat", "flow_cp_sat", "independent_verifier",
                  "twin_simulation"}
        self.assertEqual(CONSTRAINT_COVERAGE_VERSION, "k0.v1")
        self.assertLessEqual(required, CONSTRAINT_COVERAGE.keys())
        self.assertEqual(set(STAGES), stages)
        for domain, entry in CONSTRAINT_COVERAGE.items():
            with self.subTest(domain=domain):
                self.assertEqual(entry.stages.keys(), stages)
                self.assertLessEqual(set(entry.stages.values()), {"SUPPORTED", "EXPLICIT_REJECT", "NOT_APPLICABLE"})
                self.assertIn(entry.maturity, ("L0", "L1", "L2", "L3", "L4", "L5"))
        unknown = CONSTRAINT_COVERAGE["unknown_parameter"]
        for stage in ("discrete_cp_sat", "flow_cp_sat", "independent_verifier"):
            self.assertEqual(unknown.stages[stage], "EXPLICIT_REJECT")
        with self.assertRaises(TypeError):
            CONSTRAINT_COVERAGE["unknown_parameter"] = None
        with self.assertRaises(TypeError):
            unknown.stages["flow_cp_sat"] = "SUPPORTED"
        with self.assertRaises((FrozenInstanceError, AttributeError)):
            unknown.maturity = "L5"

    def test_graph_fields_propagate_through_plan_and_certificate(self):
        for model in MODELS:
            with self.subTest(model=model):
                graph = translate(schedulable_view(model))
                plan = plan_schedule(graph)
                cert = verify_plan(plan, graph)
                self.assertTrue(cert.verified, cert.violations)
                for status in ("", "NOT_RUN", "UNKNOWN", "MODEL_INVALID"):
                    self.assertFalse(verify_plan(replace(plan, status=status), graph).verified)
                self.assertTrue(graph.source_constraints_digest)
                alternate = schedulable_view(model)
                alternate["plant"]["shift_start"] = utc_string(alternate["plant"]["shift_start"])
                equivalent = translate(alternate)
                self.assertEqual(equivalent.source_constraints_digest, graph.source_constraints_digest)
                self.assertTrue(verify_plan(plan, equivalent).verified)
                for record in (graph, plan, cert):
                    self.assertEqual(record.constraint_coverage_version, "k0.v1")
                    self.assertEqual(record.source_constraints_digest, graph.source_constraints_digest)
                    self.assertEqual(record.normalized_constraints_digest, graph.source_constraints_digest)
                    self.assertEqual(record.missing_constraints, ())
                    self.assertEqual(record.unsupported_constraints, {})

    def test_forged_candidate_cannot_bypass_graph_fidelity(self):
        graph = translate(schedulable_view("discrete_job_shop"))
        forged = replace(plan_schedule(graph), plan_id="external-plan")
        self.assertTrue(forged.feasible)
        for update in ({"missing_constraints": ({"operation_id": "form", "field": "duration_s"},)},
                       {"normalized_constraints_digest": "0" * 64}):
            with self.subTest(update=update):
                broken = replace(graph, **update)
                with self.assertRaises(FidelityError):
                    plan_schedule(broken)
                cert = verify_plan(forged, broken)
                self.assertFalse(cert.verified)
                self.assertTrue(cert.violations)
                self.assertRegex(str(cert.violations).lower(), r"fidelity|digest|missing_constraints")

    def test_all_process_and_operation_parameters_default_deny_on_both_paths(self):
        for model in MODELS:
            base = schedulable_view(model)
            plan = plan_schedule(translate(base))
            self.assertTrue(plan.feasible)
            for source, key in (("process", "custom_process_flag"), ("operation", "custom_operation_flag"),
                                ("process", "max_wait_s")):
                with self.subTest(model=model, source=source, key=key):
                    view = deepcopy(base)
                    if source == "operation":
                        view["processes"]["operations"][-1]["parameters"][key] = 4
                    else:
                        view["orders"][0]["process_parameters"] = {key: 4}
                    graph = translate(view)
                    owner = (view["processes"]["operations"][-1]["operation_id"] if source == "operation"
                             else graph.orders[view["orders"][0]["order_id"]].process_id)
                    with self.assertRaises(CoverageError) as exc:
                        plan_schedule(graph, strategy=model)
                    self.assertIn(key, str(exc.exception.unsupported))
                    self.assertIn(owner, str(exc.exception.unsupported))
                    forged = replace(plan, plan_id="external-plan", source_constraints_digest=graph.source_constraints_digest,
                                     normalized_constraints_digest=graph.normalized_constraints_digest)
                    cert = verify_plan(forged, graph)
                    self.assertFalse(cert.verified)
                    self.assertIn(key, str(cert.violations))
                    self.assertTrue(cert.unsupported_constraints)

    def test_unknown_descriptor_and_unassigned_process_cannot_hide_from_coverage(self):
        for model in MODELS:
            graph = translate(schedulable_view(model))
            candidate = replace(plan_schedule(graph), plan_id="external-plan")
            self.assertTrue(candidate.feasible)
            process = next(iter(graph.processes.values()))
            extra = replace(process, process_id="unassigned", parameters={"future_constraint": True})
            altered = (replace(graph, processes={**graph.processes, "unassigned": extra}),
                       replace(graph, constraints=({"kind": "future_constraint", "object_id": "line"},)))
            for broken in altered:
                with self.subTest(model=model):
                    with self.assertRaises(CoverageError) as exc:
                        plan_schedule(broken)
                    self.assertIn("future_constraint", str(exc.exception.unsupported))
                    cert = verify_plan(candidate, broken)
                    self.assertFalse(cert.verified)
                    self.assertIn("future_constraint", str(cert.violations))


class AddendumTests(TestCase):
    def test_external_actions_and_non_executable_plans_cannot_be_staged(self):
        graph = simple(180)
        base = plan_schedule(graph)
        self.assertTrue(base.feasible)
        self.assertTrue(base.dispatch_executable)
        self.assertEqual(base.pending_external_actions, ())
        ring = self.enterContext(RustRing0Bridge())
        temp = self.enterContext(TemporaryDirectory(dir=ROOT / ".tmp"))
        coord = ApprovalCoordinator(build_fake_bundle(), ring, SagaWalStore(Path(temp) / "wal.sqlite3"),
                                    graph.plant_namespace, sync_graph=lambda *_: graph)
        for index, changes in enumerate(({"dispatch_executable": False},
                                         {"pending_external_actions": ({"action": "warehouse_reservation"},)})):
            with self.subTest(changes=changes):
                plan = coord.register_plan(replace(base, plan_id=f"review-{index}", **changes))
                cert = coord.register_cert(verify_plan(plan, graph))
                self.assertTrue(cert.verified, cert.violations)
                with self.assertRaises(ValueError):
                    coord.stage_dispatch(plan.plan_id, cert.cert_id)
                self.assertEqual(coord.list_tickets(), ())
                self.assertEqual(ring.list_audit(), ())

    def test_solver_timeout_without_incumbent_never_diagnoses_infeasibility(self):
        original_solve = cp_model.CpSolver.solve

        def expired(solver, model):
            solver.parameters.max_time_in_seconds = 0
            return original_solve(solver, model)

        for model in MODELS:
            with self.subTest(model=model):
                graph = translate(schedulable_view(model))
                with patch.object(cp_model.CpSolver, "solve", expired):
                    plan = plan_schedule(graph, diagnose_thresholds=True)
                self.assertEqual(plan.status, "UNKNOWN")
                self.assertFalse(plan.feasible)
                self.assertEqual(plan.operations, ())
                self.assertFalse(plan.material_shortages)
                self.assertFalse(plan.infeasibility_explanation)
                self.assertFalse(plan.critical_thresholds)
                cert = verify_plan(plan, graph)
                self.assertFalse(cert.verified)
                self.assertEqual(cert.smt_status, "UNKNOWN")

    def test_invalid_cp_model_does_not_create_a_conflict_proof(self):
        original_solve = cp_model.CpSolver.solve

        def invalid(solver, model):
            model.new_int_var(2, 1, "empty_domain")
            return original_solve(solver, model)

        for model in MODELS:
            with self.subTest(model=model):
                graph = translate(schedulable_view(model))
                with patch.object(cp_model.CpSolver, "solve", invalid):
                    plan = plan_schedule(graph)
                self.assertEqual((plan.status, plan.feasible), ("MODEL_INVALID", False))
                self.assertFalse(plan.infeasibility_explanation)
                self.assertFalse(plan.material_shortages)
                cert = verify_plan(plan, graph)
                self.assertFalse(cert.verified)
                self.assertEqual(cert.smt_status, "MODEL_INVALID")

    def test_discrete_timeout_after_first_objective_retains_feasible_incumbent(self):
        original_solve = cp_model.CpSolver.solve
        outcomes = []

        def expire_second_objective(solver, model):
            if outcomes:
                solver.parameters.max_time_in_seconds = 0
            status = original_solve(solver, model)
            outcomes.append(solver.status_name(status))
            return status

        graph = simple(180)
        with patch.object(cp_model.CpSolver, "solve", expire_second_objective):
            plan = plan_schedule(graph)
        self.assertEqual(outcomes, ["OPTIMAL", "UNKNOWN"])
        self.assertEqual((plan.status, plan.feasible), ("FEASIBLE", True))
        self.assertTrue(verify_plan(plan, graph).verified)

    def test_proved_infeasibility_preserves_sufficient_conflict_contract(self):
        for model in MODELS:
            with self.subTest(model=model):
                graph = translate(schedulable_view(model))
                plan = plan_schedule(graph, horizon_s=1)
                self.assertEqual(plan.status, "INFEASIBLE")
                self.assertFalse(plan.feasible)
                explanation = plan.infeasibility_explanation
                self.assertTrue(explanation["sufficient_conflict_set"])
                self.assertEqual(explanation["conflict_set"], explanation["sufficient_conflict_set"])
                self.assertEqual(explanation["proof_level"], "sufficient")
                self.assertTrue(explanation["method"])
