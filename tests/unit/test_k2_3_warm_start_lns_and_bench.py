"""Check the initial CP model, accepted neighborhoods, and the paired benchmark design."""

from dataclasses import asdict, replace
from hashlib import sha256
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from ortools.sat.python import cp_model

from iuos.app.mcp_server import _tool_arguments
from iuos.domain.plan_identity import candidate_id, plan_digest
from iuos.engine import plan_schedule, verify_plan
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph
from tests.unit.test_k2_1_freeze_window import aps_rows, cell, schedule


def observed_solve(graph, **options):
    observations = []
    original = cp_model.CpSolver.solve

    def capture(solver, model, *args, **kwargs):
        if not observations:
            hint = model.proto.solution_hint
            entries = tuple(zip(hint.vars, hint.values, strict=True))
            plain = model.clone()
            plain.clear_hints()
            observations.append((sha256(str(plain.proto).encode()).hexdigest(), entries))
        return original(solver, model, *args, **kwargs)

    with patch.object(cp_model.CpSolver, "solve", capture):
        result = plan_schedule(graph, objective="reschedule_stable", **options)
    return result, observations[0]


class SearchStrategyTests(TestCase):
    def test_legacy_objectives_can_refine_without_a_baseline(self):
        for strategy in (JOB, FLOW):
            with self.subTest(strategy=strategy):
                graph = checked_graph(cell(strategy, rush=True))
                original = plan_schedule(graph)
                refined = plan_schedule(graph, use_lns=True, random_seed=0)
                self.assertFalse(refined.has_baseline)
                self.assertEqual(refined.search_telemetry["baseline_hints"], 0)
                self.assertEqual(original.objective, refined.objective)
                self.assertEqual(original.objective_score, refined.objective_score)
                self.assertTrue(verify_plan(refined, graph).verified)

    def test_only_hints_change_in_the_first_global_model(self):
        for strategy in (JOB, FLOW):
            with self.subTest(strategy=strategy):
                view = cell(strategy, rush=True)
                baseline = schedule(checked_graph(view))
                view["schedules"] = [dict(r, allocation_id=r["order_id"] + "/" + r["allocation_id"]) for r in aps_rows(baseline)]
                graph = checked_graph(view)
                cold, (cold_proto, no_hints) = observed_solve(graph, use_warm_start=False)
                warm, (warm_proto, hints) = observed_solve(graph)
                self.assertEqual(no_hints, ())
                self.assertTrue(hints)
                self.assertEqual(len(hints), len(dict(hints)))
                self.assertEqual(cold_proto, warm_proto)
                self.assertEqual(warm.search_telemetry["baseline_hints"], len(hints))
                self.assertEqual(warm.plan_id, cold.plan_id)
                self.assertTrue(verify_plan(warm, graph).verified)

    def test_real_neighborhoods_keep_incumbent_or_improve_it(self):
        for strategy in (JOB, FLOW):
            with self.subTest(strategy=strategy):
                graph = checked_graph(cell(strategy, rush=True))
                baseline = schedule(graph)
                options = dict(objective="reschedule_stable", baseline_plan=baseline, random_seed=109,
                               use_lns=True, lns_neighborhood_size=2)
                plan = plan_schedule(graph, **options)
                again = plan_schedule(graph, **options)
                self.assertEqual(plan.plan_id, again.plan_id)
                cert = verify_plan(plan, graph)
                self.assertTrue(cert.verified, cert.violations)
                events = plan.search_telemetry["lns_neighborhoods"]
                self.assertTrue(events)
                for attempt in events:
                    self.assertLessEqual(tuple(attempt["after"]), tuple(attempt["before"]))
                    self.assertTrue(attempt["free_instances"])
                    self.assertTrue(attempt["fixed_instances"])
                    self.assertTrue(set(attempt["free_instances"]).isdisjoint(attempt["fixed_instances"]))
                instrumented = replace(plan, search_telemetry={"solve_ms": 42.0, "random_seed": 811})
                self.assertEqual(candidate_id(instrumented), plan.plan_id)
                self.assertEqual(plan_digest(instrumented), cert.plan_digest)
                self.assertEqual(verify_plan(instrumented, graph).change_digest, cert.change_digest)

    def test_search_options_are_typed_at_both_public_boundaries(self):
        valid = dict(use_warm_start=False, use_lns=True, random_seed=101, lns_neighborhood_size=7)
        self.assertEqual(_tool_arguments("iuos_plan_schedule", valid), valid)
        graph = checked_graph(cell(JOB))
        for key, value in (("use_warm_start", 1), ("use_lns", None), ("lns_neighborhood_size", 0),
                           ("random_seed", True), ("random_seed", 2**31)):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                plan_schedule(graph, **{key: value})


class BenchmarkDesignTests(TestCase):
    def test_seeded_cut_contains_declared_material_and_rolling_disturbances(self):
        from scripts.bench_kernel_cases import make_case
        from iuos.domain import sha256_hex
        one, baseline, meta = make_case(100, 112)
        two, repeated, _ = make_case(100, 112)
        changed, _, _ = make_case(100, 113)
        self.assertEqual(sha256_hex(one), sha256_hex(two))
        self.assertEqual(plan_digest(baseline), plan_digest(repeated))
        self.assertNotEqual(sha256_hex(one), sha256_hex(changed))
        visits = {(op.order_id, op.operation_id.removesuffix("/" + op.unit_id)) for op in baseline.operations}
        self.assertEqual(len(visits), meta["active_operations"])
        stock = one.material_supplies
        consumption = set()
        for req in one.material_requirements:
            orders = [req["order_id"]] if req.get("order_id") else one.orders
            supplies = [r for r in stock if r["item_id"] == req["item_id"]]
            self.assertGreaterEqual(len({s["warehouse_id"] for s in supplies}), 2)
            self.assertGreaterEqual(len({s["available_s"] for s in supplies}), 2)
            consumption.update((order, req["operation_id"]) for order in orders)
        self.assertEqual(len(visits & consumption) * 5, len(visits))
        self.assertEqual(len(consumption), meta["material_operations"])
        self.assertTrue(one.planning.flow.sequence_setup)
        self.assertTrue(any(row["status"] == "hold" for row in one.units))
        self.assertEqual(sum(len(r.unavailable_windows) for r in one.resources.values()), meta["outage_windows"])

    def test_ci_uses_the_recorded_limits_and_rejects_unpaired_comparisons(self):
        from scripts.bench_kernel_stats import compare_baseline
        arm = dict(group="A", operations=100, mode="cold_start")
        limits = dict(**arm, phase_p95_ceiling_ms={"total_ms": 100}, min_verified_incumbents=29)
        good = dict(**arm, timings_ms={"total_ms": {"p95": 99}}, verified_incumbents=30)
        reference = dict(environment={"os": "sample"}, seeds=[101], cases={"source": {}}, summaries=[good],
                         configuration={"budgets_s": {"100": 1}}, calibrated_ci_thresholds={"arms": [limits]})
        worse = dict(good, timings_ms={"total_ms": {"p95": 121}}, verified_incumbents=28)
        self.assertFalse(compare_baseline(reference, reference))
        self.assertEqual(len(compare_baseline(dict(reference, summaries=[worse]), reference)), 2)
        for altered in (dict(environment={"os": "different"}), dict(configuration={"budgets_s": {"100": 2}}),
                        dict(cases={"other cut": {}})):
            with self.assertRaises(ValueError):
                compare_baseline(dict(reference, **altered), reference)

    def test_two_separate_three_arm_experiments_reject_a_changed_model_or_budget(self):
        from scripts.bench_kernel_solver import experiments
        from scripts.bench_kernel_stats import validate_pairs
        rows = []
        for spec in experiments():
            case = (spec.operations, spec.seed)
            rows.append(dict(asdict(spec), case_digest=case, model_digest=(*case, spec.freeze_horizon_s),
                             num_search_workers=1))
        result = validate_pairs(rows)
        self.assertEqual((result["runs"], result["matched_triplets"], result["unique_seeded_cases"]), (360, 120, 90))
        for edit in ({"budget_s": 73}, {"model_digest": "different model"}, {"use_warm_start": True}):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                validate_pairs([dict(rows[0], **edit), *rows[1:]])

    def test_quantiles_use_observations_and_have_no_gap_for_an_empty_sample(self):
        from scripts.bench_kernel_stats import distribution
        self.assertEqual(distribution(range(1, 31)), dict(n=30, p50=15, p95=29, max=30))
        self.assertEqual(distribution([None]), dict(n=0, p50=None, p95=None, max=None))

    def test_report_validator_replays_the_controlled_measurements(self):
        from scripts.bench_kernel_solver import experiments
        from scripts.bench_kernel_stats import PHASES, summarize, validate_pairs, validate_report
        seeds = list(range(101, 131))
        rows = [dict(asdict(s), case_digest=f"{s.operations}/{s.seed}", model_digest=f"{s.seed}/{s.freeze_horizon_s}",
                     num_search_workers=1, feasible=True, verified=True, timeout=False, optimal_proof=True,
                     status="OPTIMAL", gap_pct=0., plan_retention_rate=1., sequence_displacement_l1=0,
                     resource_reassignments_count=0, **dict.fromkeys(PHASES, 1.)) for s in experiments()]
        sample = dict(seeds=seeds, environment={"num_search_workers": 1}, runs=rows,
                      paired_validation=validate_pairs(rows), summaries=summarize(rows))
        self.assertTrue(validate_report(sample)["valid"])
        with self.assertRaises(ValueError):
            validate_report(dict(sample, runs=[dict(rows[0], verified=False), *rows[1:]]))

    def test_saved_measurements_and_search_diagnostics(self):
        from scripts.bench_kernel_stats import validate_report
        path = Path(__file__).resolve().parents[2] / ".tmp" / "kernel_bench_report.json"
        if not path.is_file():
            self.skipTest("No measured cohort. Run scripts/bench_kernel_solver.py to create the local report.")
        report = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(validate_report(report)["valid"])
        self.assertEqual(report["seeds"], list(range(101, 131)))
        self.assertEqual(len(report["summaries"]), 12)
        for key in ("os", "cpu_model", "physical_cores", "logical_cores", "python", "ortools", "z3"):
            self.assertTrue(report["environment"][key], key)
        self.assertEqual([len(report["tables"][g]) for g in ("A", "B")], [9, 3])
        self.assertEqual(len(report["calibrated_ci_thresholds"]["arms"]), 12)
        self.assertEqual(set(report["engineering_targets"]), {"100", "300", "1000"})
        for row in report["runs"]:
            self.assertLessEqual(row["model_build_ms"] + row["solve_ms"] + row["verify_ms"],
                                 row["total_ms"] + 0.1)
            if row["verified"]:
                self.assertEqual(row["candidate_operations"], row["operations"])
            if not row["use_warm_start"]:
                self.assertEqual(row["baseline_hints"], 0)
            if not row["use_lns"]:
                self.assertEqual(row["lns_attempts"], 0)
            for event in row["lns_neighborhoods"]:
                self.assertLessEqual(event["after"], event["before"])
