"""Every scheduling disposition has a real positive/negative witness or an explicit N/A contract."""

from dataclasses import replace
from unittest import TestCase

from iuos.adapters.southbound_fidelity import FidelityError, verify_input_fidelity
from iuos.domain.constraint_coverage import CONSTRAINT_COVERAGE, EXPLICIT_REJECT, NOT_APPLICABLE, SUPPORTED
from iuos.engine import CoverageError, plan_schedule, verify_plan
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph, cut, make_graph, rejected_graph
from tests.fakes.coverage_fidelity import fidelity_faults, fidelity_view, registry_cut, registry_faults
from tests.fakes.coverage_mutations import forge, project, retime, schedule_rows
from tests.fakes.k0_2_snapshots import repeated_inspection
from tests.fakes.k0_snapshots import translate


# Independent acceptance expectations. Adding a registry row requires a physical witness.
# A supported entry names the independent check that must catch its forged schedule.
REJECT, NA = "reject", "n/a"
WITNESSES = {
    "resource_assignment": ("resource_qualified", "resource_qualified"),
    "resource_non_overlap": ("non_overlap", "overlaps|non_overlap"),
    "shift_quota": ("shift_quota", "shift_quota"),
    "multi_capacity_resource": ("non_overlap", REJECT),
    "unavailable_windows": ("unavailable_window", "unavailable_window"),
    "precedence": ("precedence", "precedence|before.*finish"),
    "min_lag": ("min_lag", "precedence|min_lag|before arrival"),
    "max_wait_s": ("max_wait", "max_wait"),
    "finite_buffer": ("occupancy", "occupancy"),
    "buffer_intake_window": (REJECT, "intake peaks"),
    "buffer_fifo_order": ("FIFO departure overtakes", "FIFO entry"),
    "buffer_resequence_policy": (REJECT, REJECT),
    "buffer_soak_rack": (REJECT, REJECT),
    "time_phased_material": ("time_phased_material", "material.*shortage"),
    "material_consume_at_end": ("material_lot", "material_lot"),
    "multi_warehouse_overlap": ("material_lot", "material_lot"),
    "earmarked_supply": ("material_lot", "material_lot"),
    "order_scoped_material": ("material_lot", "material_lot"),
    "intermediate_material_issue": ("time_phased_material", REJECT),
    "execution_locks": ("execution_progress", "execution_progress|recorded execution"),
    "hard_deadline": ("deadline", "deadline"),
    "soft_deadline": ("tardiness", "tardiness"),
    "operation_dag": ("precedence", REJECT),
    "unit_routing": (REJECT, "coverage expects"),
    "sequence_setup": (REJECT, "insufficient time.*setup"),
    "run_length_bounds": (REJECT, "outside its bounds"),
    "sliding_window_caps": (REJECT, "sliding window.*peaks"),
    "resource_cycle_s": (REJECT, "processing duration"),
    "unit_hold_scrapped": ("held_station|unit_hold_scrapped", "held_station|unit_hold_scrapped"),
    "unit_rework_repair": ("coverage|routing|reentry|missing.*visit",) * 2,
    "subassembly_routing": ("subassembly_routing|operation_coverage|assembly_kitting",) * 2,
    "assembly_kitting": ("assembly_kitting",) * 2,
    "component_shortage": ("component_shortage",) * 2,
    "assembly_rebinding": ("assembly_rebinding",) * 2,
    "unknown_parameter": (REJECT, REJECT),
    "plc_constants": (NA, NA),
    "bom_components": ("time_phased_material", REJECT),
    "ambiguous_operation_instance": (REJECT, REJECT),
    "flow_reentry": (NA, "coverage|routing|reentry|missing.*visit"),
    "flow_operation_lag": (NA, "precedence|min_lag|before arrival"),
    "flow_operation_assignment": (NA, "resource_qualified"),
    "flow_operation_precedence": (NA, REJECT),
    "unmapped_unit_position": (REJECT, REJECT),
}


def solve(graph, domain=""):
    as_of = next(iter(graph.executions.values())).actual_ends_at if domain == "execution_locks" else None
    return plan_schedule(graph, approval_lead_seconds=0, objective="makespan", allow_tardiness=domain == "soft_deadline",
                         as_of=as_of)


class ConstraintCoverageMatrix(TestCase):
    def assert_field_loss(self, view, broken, field):
        with self.assertRaises(FidelityError) as failure:
            verify_input_fidelity(view, broken)
        self.assertTrue(failure.exception.missing_constraints)
        self.assertIn(field, str(failure.exception.missing_constraints))

    def test_every_registry_domain_has_an_input_fidelity_deletion_witness(self):
        for model in (JOB, FLOW):
            seen = set()
            view = registry_cut(model)
            for domains, field, altered in registry_faults(checked_graph(view)):
                with self.subTest(model=model, domains=domains):
                    self.assert_field_loss(view, altered, field)
                seen.update(domains)
            lane = cut(model, 1)
            graph = checked_graph(lane)
            buf = dict(graph.buffers[0], kind="random_access")
            self.assert_field_loss(lane, replace(graph, buffers=(buf,)), "kind")
            seen.add("buffer_fifo_order")
            route = cut(model, 1)
            u = route["units"][0]
            u["route"].append("form")
            u["operation_instances"] = [dict(operation_id=stage, visit_index=n, operation_instance_id=f"visit-{i}")
                                        for i, (stage, n) in enumerate(zip(u["route"], (1, 1, 2), strict=True))]
            bound = checked_graph(route)
            unit, = bound.units
            truncated = dict(unit, route=unit["route"][:-1])
            self.assert_field_loss(route, replace(bound, units=(truncated,)), "route")
            ambiguous = [*unit["operation_instances"]]
            ambiguous[-1] = dict(ambiguous[-1], operation_instance_id=ambiguous[0]["operation_instance_id"])
            self.assert_field_loss(route, replace(bound, units=(dict(unit, operation_instances=ambiguous),)), "operation_instance_id")
            seen.update(("flow_reentry", "ambiguous_operation_instance"))
            repair_view = cut(model, 1)
            repair_view["units"][0]["status"] = "repair"
            repairing = checked_graph(repair_view)
            active, = repairing.units
            self.assert_field_loss(repair_view, replace(repairing, units=(dict(active, status="normal"),)), "status")
            seen.add("unit_rework_repair")
            self.assertEqual(seen, set(CONSTRAINT_COVERAGE))

    def test_deleting_one_translated_constraint_is_a_locatable_fidelity_failure(self):
        for model in (JOB, FLOW):
            view = fidelity_view(model)
            graph = checked_graph(view)
            self.assertEqual(graph.source_constraints_digest, graph.normalized_constraints_digest)
            for field, altered in fidelity_faults(graph):
                with self.subTest(model=model, field=field), self.assertRaises(FidelityError) as failure:
                    verify_input_fidelity(view, altered)
                missing = failure.exception.missing_constraints
                self.assertTrue(missing)
                self.assertIn(field, str(missing))

    def test_registry_has_an_explicit_witness_for_every_strategy_and_row(self):
        self.assertEqual(set(CONSTRAINT_COVERAGE), set(WITNESSES))
        self.assertEqual(CONSTRAINT_COVERAGE["unit_rework_repair"].maturity, "L5")
        self.assertEqual(CONSTRAINT_COVERAGE["assembly_rebinding"].maturity, "L4")
        for domain in ("material_consume_at_end", "multi_warehouse_overlap", "earmarked_supply", "order_scoped_material"):
            self.assertEqual(CONSTRAINT_COVERAGE[domain].maturity, "L4")
            self.assertTrue(all(v == SUPPORTED for v in CONSTRAINT_COVERAGE[domain].stages.values()))
        for domain, pair in WITNESSES.items():
            for stage, witness in zip(("discrete_cp_sat", "flow_cp_sat"), pair, strict=True):
                with self.subTest(domain=domain, stage=stage):
                    expected = {REJECT: EXPLICIT_REJECT, NA: NOT_APPLICABLE}.get(witness, SUPPORTED)
                    self.assertEqual(CONSTRAINT_COVERAGE[domain].stages[stage], expected)

    def check_supported(self, model, domain, violation):
        if domain == "component_shortage":
            self.check_shortage(model)
            return
        graph = make_graph(model, domain)
        plan = solve(graph, domain)
        self.assertTrue(plan.feasible, plan.infeasibility_explanation)
        self.assertIn(domain, plan.covered_constraints)
        positive = verify_plan(plan, graph)
        self.assertTrue(positive.verified, positive.violations)
        self.assertEqual(positive.smt_status, "UNSAT")
        self.assertIn(domain, positive.covered_constraints)
        counterexample = verify_plan(forge(graph, plan, domain), graph)
        self.assertFalse(counterexample.verified)
        self.assertEqual(counterexample.smt_status, "SAT")
        self.assertRegex(str(counterexample.counterexample["violations"]), violation)

    def check_shortage(self, model):
        from tests.helpers.marriage_cases import marriage_view
        view = marriage_view(model)
        available = checked_graph(view)
        plan = solve(available)
        self.assertTrue(verify_plan(plan, available).verified)
        view["assemblies"][0]["slots"][0]["quantity"] += 1
        view["assemblies"][0]["kitting_ready"] = False
        shortage = checked_graph(view)
        failed = solve(shortage)
        self.assertEqual(failed.status, "INFEASIBLE")
        self.assertIn("component_shortage", failed.covered_constraints)
        for key in ("conflict_set", "sufficient_conflict_set"):
            self.assertIn("component_shortage", str(failed.infeasibility_explanation[key]))
        forged = replace(plan, source_constraints_digest=shortage.source_constraints_digest,
                         normalized_constraints_digest=shortage.normalized_constraints_digest,
                         covered_constraints=failed.covered_constraints)
        refused = verify_plan(forged, shortage)
        self.assertFalse(refused.verified)
        self.assertIn("component_shortage", str(refused.violations))

    def check_rejected(self, model, domain, clean):
        graph = rejected_graph(model, domain)
        with self.assertRaises(CoverageError) as rejected:
            solve(graph)
        self.assertEqual(rejected.exception.strategy_id, model)
        self.assertTrue(rejected.exception.unsupported.get(domain), rejected.exception.unsupported)
        forged = replace(clean, source_constraints_digest=graph.source_constraints_digest,
                         normalized_constraints_digest=graph.normalized_constraints_digest,
                         version_tokens=graph.version_tokens, snapshot_id=graph.snapshot_id)
        cert = verify_plan(forged, graph)
        self.assertFalse(cert.verified)
        self.assertTrue(cert.unsupported_constraints.get(domain), cert.violations)
        self.assertEqual(cert.violations[0]["invariant"], "constraint_coverage")

    def check_not_applicable(self, model, domain, clean):
        if domain == "plc_constants":
            view = cut(model, 1)
            view["processes"]["operations"][0]["parameters"]["FeedRate"] = 16
            graph = checked_graph(view)
            if model == FLOW:
                # Flow has no PLC parameter consumer. Only discrete grants passthrough.
                with self.assertRaises(CoverageError) as refused:
                    solve(graph)
                self.assertIn(domain, refused.exception.unsupported)
                self.assertIn(domain, verify_plan(clean, graph).unsupported_constraints)
                return
        elif domain == "flow_reentry":
            graph = checked_graph(repeated_inspection())
        else:
            counterpart = {"flow_operation_lag": "min_lag", "flow_operation_assignment": "resource_assignment",
                           "flow_operation_precedence": "operation_dag"}[domain]
            graph = make_graph(model, counterpart)
        plan = solve(graph)
        self.assertTrue(plan.feasible)
        certificate = verify_plan(plan, graph)
        self.assertTrue(certificate.verified, certificate.violations)
        self.assertNotIn(domain, plan.covered_constraints)
        self.assertNotIn(domain, certificate.covered_constraints)

    def test_all_rows_against_both_real_solver_and_verifier_entry_points(self):
        for i, model in enumerate((JOB, FLOW)):
            graph = translate(cut(model))
            clean = solve(graph)
            self.assertTrue(clean.feasible)
            for domain, pair in WITNESSES.items():
                witness = pair[i]
                with self.subTest(model=model, domain=domain):
                    if witness == REJECT:
                        self.check_rejected(model, domain, clean)
                    elif witness == NA:
                        self.check_not_applicable(model, domain, clean)
                    else:
                        self.check_supported(model, domain, witness)

    def test_75_second_transfer_with_one_second_maximum_wait(self):
        for model, buffer_lag in ((JOB, 0), (FLOW, 0), (JOB, 75), (FLOW, 75)):
            with self.subTest(model=model, buffer_lag=buffer_lag):
                v = cut(model, 1)
                first, second = v["processes"]["operations"]
                first["min_lag_s"] = 75
                v["buffers"][0]["min_lag_s"] = buffer_lag
                second["parameters"]["max_wait_s"] = 1
                graph = translate(v)
                processes = list(graph.processes.values())
                ops = {op.operation_id: op for p in processes for op in p.operations}
                self.assertEqual(ops["form"].min_lag_s, 75)
                self.assertEqual(ops["finish"].parameters["max_wait_s"], 1)
                failed = solve(graph)
                self.assertEqual(failed.status, "INFEASIBLE")
                self.assertFalse(failed.feasible)
                self.assertIn("max_wait_s", str(failed.infeasibility_explanation["sufficient_conflict_set"]))
                del second["parameters"]["max_wait_s"]
                first["min_lag_s"] = 0
                clean_graph = translate(v)
                clean = solve(clean_graph)
                self.assertTrue(verify_plan(clean, clean_graph).verified)
                raw, rows = schedule_rows(clean_graph, clean)
                a, b = (next(r for r in rows if r["stage"] == s) for s in ("form", "finish"))
                retime(b, a["wire"]["end_s"] + 75)
                forged = replace(project(clean_graph, clean, raw, rows), version_tokens=graph.version_tokens,
                                 source_constraints_digest=graph.source_constraints_digest,
                                 normalized_constraints_digest=graph.normalized_constraints_digest)
                self.assertEqual(b["wire"]["start_s"] - a["wire"]["end_s"], 75)
                cert = verify_plan(forged, graph)
                self.assertFalse(cert.verified)
                self.assertIn("max_wait", {row["invariant"] for row in cert.violations})
