"""Static kitting must survive translation, solving, independent certification and physical replay."""

import ast
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from iuos.app.what_if_api import _plan_rows
from iuos.domain.canonical import _normalize
from iuos.engine import ApprovalCoordinator, SagaWalStore, plan_schedule, verify_plan
from iuos.engine._flow_rules import verify_flow_rules
from iuos.ring0 import RustRing0Bridge
from tests.fakes.automotive_emitter.model import example
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph, stamp
from tests.fakes.industrial import build_fake_bundle
from tests.helpers.exhaustive_oracle import Slot, feasible, solve
from tests.helpers.marriage_cases import assembly_problem, marriage_view, opening_component, staged_child, two_pack_rack, z3_optimum
from twin_hub.simulation import RunStore


ROOT = Path(__file__).resolve().parents[2]


def candidate(graph, **options):
    return plan_schedule(graph, objective="makespan", approval_lead_seconds=0, **options)


def visits(view, plan):
    return {(r["unit_id"], r["operation_id"]): r for r in _plan_rows(plan, view)}


def replay(view, plan):
    return RunStore().create(view, _plan_rows(plan, view),
                             material_lot_allocations=_normalize(plan.material_lot_allocations))["tracks"]["candidate"]


def move_join(plan, start):
    """Alter the signed operations and the raw projection together to avoid a superficial mismatch."""
    ops = []
    for op in plan.operations:
        if op.unit_id != "VIN" or "marriage" not in op.operation_id:
            ops.append(op)
            continue
        delay = timedelta(seconds=start - op.start_s)
        end = start + op.duration_s
        ops.append(replace(op, start_s=start, end_s=end, start_min=start // 60, end_min=end // 60,
                           starts_at=(datetime.fromisoformat(op.starts_at) + delay).isoformat(),
                           ends_at=(datetime.fromisoformat(op.ends_at) + delay).isoformat()))
    raw = _normalize(plan.flow_result)
    if raw:
        for row in raw["stages"]["JOIN"]:
            if row["unit"] == "VIN":
                duration = row["end_s"] - row["start_s"]
                row.update(start_s=start, end_s=start + duration)
        raw["makespan_s"] = max(op.end_s for op in ops)
    makespan = max(op.end_s for op in ops)
    return replace(plan, operations=tuple(ops), flow_result=raw, makespan_s=makespan, makespan_min=(makespan + 59) // 60)


class AssemblyMarriageTests(TestCase):
    def assert_verified(self, plan, graph):
        self.assertTrue(plan.feasible, plan.infeasibility_explanation)
        cert = verify_plan(plan, graph)
        self.assertTrue(cert.verified, cert.violations)
        self.assertEqual(cert.smt_status, "UNSAT")
        return cert

    def assert_stages_locally(self, graph, plan, cert):
        with TemporaryDirectory(dir=ROOT / ".tmp") as folder, RustRing0Bridge() as ring:
            coord = ApprovalCoordinator(build_fake_bundle(), ring, SagaWalStore(Path(folder) / "wal.sqlite3"),
                                        graph.plant_namespace, sync_graph=lambda *_: graph)
            coord.register_plan(plan)
            coord.register_cert(cert)
            staged = coord.stage_dispatch(plan.plan_id, cert.cert_id)
            self.assertEqual(staged.status.value, "pending")
            self.assertEqual(staged.operations, plan.operations)

    def assert_twin(self, view, plan):
        track = replay(view, plan)
        steps = {(r["unit_id"], r["operation_id"]): r for r in track["operations"]}
        expected = visits(view, plan)
        self.assertEqual(set(steps), set(expected))
        for key, step in steps.items():
            self.assertEqual((step["start_s"], step["end_s"]), (expected[key]["start_s"], expected[key]["end_s"]), key)
        return track

    def test_shipped_assembly_snapshot_delegates_component_work_and_stages_the_certified_plan(self):
        view = example("assembly")
        with patch("iuos.adapters.southbound_graph.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat(view["captured_at"])
            graph = checked_graph(view)
        plan = candidate(graph)
        cert = self.assert_verified(plan, graph)
        expected = {("potting-01", "potting"), ("chassis-01", "chassis"), ("PACK-01", "join")}
        ops = visits(view, plan)
        self.assertEqual(set(ops), expected)
        self.assertEqual(plan.covered_constraints.count("assembly_kitting"), 1)
        self.assertIn("subassembly_routing", plan.covered_constraints)
        self.assertGreaterEqual(ops["PACK-01", "join"]["start_s"] - ops["potting-01", "potting"]["end_s"], 900)
        self.assertTrue(plan.dispatch_executable)
        self.assertFalse(plan.pending_external_actions)
        track = self.assert_twin(view, plan)
        for issues in (plan.material_lot_allocations, track["material_lot_allocations"]):
            issue, = issues
            self.assertEqual((issue["unit_id"], issue["supply_id"], issue["allocated_quantity"]), ("potting-01", "opening-resin", 1))
        self.assert_stages_locally(graph, plan, cert)

    def test_micros_agree_on_earliest_marriage_and_impossible_waits_or_deadlines(self):
        scenarios = (({}, 5), (dict(lag=2), 7), (dict(lag=2, wait=2), 7), (dict(lag=3, wait=2), None),
                     (dict(delay=4, lag=1), 10), (dict(delay=4, lag=1, due=9), None),
                     (dict(deep=True, lag=1), 8), (dict(deep=True, lag=1, due=7), None))
        for model in (JOB, FLOW):
            for options, expected in scenarios:
                with self.subTest(model=model, options=options):
                    view = marriage_view(model, **options)
                    graph = checked_graph(view)
                    problem = assembly_problem(view)
                    optimum = solve(problem)
                    self.assertEqual(optimum.makespan if optimum else None, expected)
                    self.assertEqual(z3_optimum(view), expected)
                    plan = candidate(graph)
                    if expected is None:
                        self.assertEqual(plan.status, "INFEASIBLE")
                        conflict = plan.infeasibility_explanation["conflict_set"]
                        self.assertEqual(conflict, plan.infeasibility_explanation["sufficient_conflict_set"])
                        self.assertIn("assembly_kitting", str(conflict))
                    else:
                        self.assert_verified(plan, graph)
                        self.assertEqual((plan.status, plan.makespan_s), ("OPTIMAL", expected))
                        slots = {f"{uid}/{op}": Slot(row["resource_ids"][0], row["start_s"], row["end_s"])
                                 for (uid, op), row in visits(view, plan).items()}
                        self.assertTrue(feasible(problem, slots))

    def test_automotive_battery_chassis_and_cell_use_physical_routes_and_per_line_cycle(self):
        view = marriage_view(FLOW, deep=True, delay=4, lag=2, wait=2, fast_line=True)
        graph = checked_graph(view)
        plan = candidate(graph)
        cert = self.assert_verified(plan, graph)
        self.assertEqual(plan.makespan_s, 9)
        steps = visits(view, plan)
        self.assertEqual(set(steps), {("cell-01", "cell"), ("battery-01", "battery"), ("chassis-01", "chassis"), ("VIN", "marriage")})
        battery = steps["battery-01", "battery"]
        self.assertEqual((battery["start_s"], battery["end_s"]), (4, 5))
        self.assertEqual(steps["VIN", "marriage"]["start_s"], 7)
        self.assert_twin(view, plan)
        self.assert_stages_locally(graph, plan, cert)

    def test_marriage_level_exact_wait_pushes_the_shorter_sibling_back(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = marriage_view(model)
                view["assemblies"][0].update(transfer_lag_s=2, max_wait_s=2)
                graph = checked_graph(view)
                plan = candidate(graph)
                self.assert_verified(plan, graph)
                self.assertEqual(plan.makespan_s, 7)
                steps = visits(view, plan)
                self.assertEqual(steps["VIN", "marriage"]["start_s"], 5)
                for uid, stage in (("chassis-01", "chassis"), ("battery-01", "battery")):
                    self.assertEqual(steps[uid, stage]["end_s"], 3)

    def test_prebuilt_bound_stock_is_available_without_creating_an_operation(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = marriage_view(model, lag=3)
                view["units"][0]["route"] = []
                graph = checked_graph(view)
                plan = candidate(graph)
                self.assert_verified(plan, graph)
                self.assertEqual(plan.makespan_s, 5)
                self.assertEqual({op.unit_id for op in plan.operations}, {"chassis-01", "VIN"})
                self.assertEqual(solve(assembly_problem(view)).makespan, 5)

    def test_unavailable_bound_child_or_underfilled_locked_slot_is_a_proven_component_shortage(self):
        for model in (JOB, FLOW):
            for status in ("hold", "scrapped", "underfilled"):
                with self.subTest(model=model, status=status):
                    view = marriage_view(model)
                    row = view["assemblies"][0]
                    row["kitting_ready"] = False
                    if status == "underfilled":
                        row["slots"][0]["quantity"] = 2
                    else:
                        view["units"][0]["status"] = status
                    self.assertIsNone(solve(assembly_problem(view)))
                    graph = checked_graph(view)
                    plan = candidate(graph)
                    self.assertFalse(plan.feasible)
                    self.assertEqual(plan.status, "INFEASIBLE")
                    failure = plan.infeasibility_explanation
                    self.assertEqual(failure["conflict_set"], failure["sufficient_conflict_set"])
                    self.assertIn("component_shortage", str(failure["conflict_set"]))
                    self.assertIn("battery", str(failure["conflict_set"]))
                    self.assertFalse(verify_plan(plan, graph).verified)

    def test_substitution_excludes_an_unlisted_child_already_owned_by_a_parent(self):
        for model in (JOB, FLOW):
            view = marriage_view(model)
            row = view["assemblies"][0]
            row.update(binding_policy="rebindable", kitting_ready=False)
            row["slots"][0]["bound_unit_ids"] = []
            with self.subTest(model=model):
                graph = checked_graph(view)
                failed = candidate(graph)
                self.assertEqual(failed.status, "INFEASIBLE")
                self.assertIn("component_shortage", str(failed.infeasibility_explanation["sufficient_conflict_set"]))

    def test_unowned_compatible_stock_distinguishes_dynamic_rebinding_from_a_locked_shortage(self):
        for model in (JOB, FLOW):
            view = marriage_view(model)
            view["units"][0]["parent_unit_id"] = None
            kit, = view["assemblies"]
            kit.update(kitting_ready=False, binding_policy="rebindable")
            kit["slots"][0]["bound_unit_ids"] = []
            with self.subTest(model=model):
                graph = checked_graph(view)
                plan = candidate(graph)
                self.assert_verified(plan, graph)
                self.assertFalse(plan.dispatch_executable)
                self.assertTrue(plan.assembly_rebindings)
                kit["slots"][0]["binding_policy"] = "locked"
                failed = candidate(checked_graph(view))
                self.assertEqual(failed.status, "INFEASIBLE")
                self.assertIn("component_shortage", str(failed.infeasibility_explanation["sufficient_conflict_set"]))

    def test_opening_component_discharges_its_buffer_at_the_parent_marriage(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = opening_component(model)
                graph = checked_graph(view)
                plan = candidate(graph)
                self.assert_verified(plan, graph)
                self.assertEqual(visits(view, plan)["VIN", "marriage"]["start_s"], 5)
                self.assert_twin(view, plan)
                forged = verify_plan(move_join(plan, 4), graph)
                self.assertFalse(forged.verified)
                self.assertIn("finite_buffer", str(forged.violations))

    def test_forged_early_marriage_fails_independent_checks_on_both_wire_projections(self):
        for model in (JOB, FLOW):
            view = marriage_view(model, delay=3, lag=2, wait=3)
            graph = checked_graph(view)
            plan = candidate(graph)
            self.assert_verified(plan, graph)
            for bad_start in (7, 10):
                with self.subTest(model=model, bad_start=bad_start):
                    forged = move_join(plan, bad_start)
                    cert = verify_plan(forged, graph)
                    self.assertFalse(cert.verified)
                    self.assertEqual(cert.smt_status, "SAT")
                    self.assertRegex(str(cert.violations), "assembly_kitting|marriage")
                    if model == FLOW:
                        report = verify_flow_rules(graph.planning.flow.to_model(), forged.flow_result)
                        self.assertFalse(report["ok"])
                        self.assertRegex(str(report["violations"]), "assembly_kitting|marriage")

    def test_independent_verifier_checks_exclusivity_parent_cycles_and_item_compatibility(self):
        for model in (JOB, FLOW):
            view = marriage_view(model)
            graph = checked_graph(view)
            plan = candidate(graph)
            self.assert_verified(plan, graph)
            for fault in ("duplicate", "cycle", "type", "quantity"):
                damaged = deepcopy(view)
                kit = damaged["assemblies"][0]
                if fault == "duplicate":
                    kit["slots"].append(dict(kit["slots"][0], slot_id="extra-slot"))
                elif fault == "cycle":
                    damaged["units"][-1]["parent_unit_id"] = "battery-01"
                elif fault == "type":
                    kit["slots"][0]["compatible_types"] = ["motor"]
                else:
                    kit["slots"][0]["quantity"] += 1
                forged_graph = replace(graph, assemblies=damaged["assemblies"], units=damaged["units"])
                with self.subTest(model=model, fault=fault):
                    self.assertIsNone(solve(assembly_problem(damaged)))
                    cert = verify_plan(plan, forged_graph)
                    self.assertFalse(cert.verified)
                    self.assertRegex(str(cert.violations), "assembl|component|kitting|cycle|slot|parent")

    def test_subassembly_execution_lock_fixes_the_earliest_parent_start(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = marriage_view(model, lag=2)
                view["executions"] = [dict(execution_id="battery-fact", order_id="ORDER-B", operation_id="battery",
                                           unit_id="battery-01", resource_id="BAT", state="completed", completed_quantity=1,
                                           actual_starts_at=stamp(view, 1), actual_ends_at=stamp(view, 4),
                                           starts_at=stamp(view, 1), ends_at=stamp(view, 4))]
                graph = checked_graph(view)
                plan = candidate(graph, as_of=stamp(view, 4))
                self.assert_verified(plan, graph)
                steps = visits(view, plan)
                self.assertEqual((steps["battery-01", "battery"]["start_s"], steps["battery-01", "battery"]["end_s"]), (1, 4))
                self.assertGreaterEqual(steps["VIN", "marriage"]["start_s"], 6)

    def test_two_bound_units_waiting_for_one_marriage_both_occupy_the_soak_rack(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                narrow = checked_graph(two_pack_rack(model, 1))
                failed = candidate(narrow)
                self.assertEqual(failed.status, "INFEASIBLE")
                self.assertRegex(str(failed.infeasibility_explanation["conflict_set"]), "finite_buffer|assembly_kitting")
                wide = two_pack_rack(model, 2)
                graph = checked_graph(wide)
                plan = candidate(graph)
                self.assert_verified(plan, graph)
                self.assertEqual(plan.makespan_s, 9)
                steps = visits(wide, plan)
                for child in ("battery-01", "battery-02"):
                    self.assertLess(steps[child, "battery"]["end_s"], steps["VIN", "marriage"]["start_s"])

    def test_child_route_applies_its_own_wait_bounds_and_issues_a_named_lot_at_completion(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = staged_child(model)
                graph = checked_graph(view)
                plan = candidate(graph)
                self.assert_verified(plan, graph)
                self.assertEqual(plan.makespan_s, 10)
                steps = visits(view, plan)
                prep = steps["battery-01", "prep"]
                self.assertEqual((prep["start_s"], prep["end_s"]), (1, 3))
                self.assertEqual(steps["battery-01", "battery"]["start_s"], 4)
                track = self.assert_twin(view, plan)
                for claims in (plan.material_lot_allocations, track["material_lot_allocations"]):
                    claim, = claims
                    self.assertEqual((claim["unit_id"], claim["supply_id"], claim["consume_at"], claim["consume_s"]),
                                     ("battery-01", "opening-resin", "end", 3))

    def test_assembly_oracle_extension_only_uses_static_stdlib_dependencies(self):
        source = ROOT / "tests/helpers/oracle_kitting.py"
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn(node.module.split(".")[0], sys.stdlib_module_names)
                self.assertNotIn(node.module.split(".")[0], {"importlib", "iuos", "ortools", "z3"})
            elif isinstance(node, ast.Import):
                self.assertTrue(all(a.name.split(".")[0] in sys.stdlib_module_names for a in node.names))
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, {"eval", "exec", "__import__"})
