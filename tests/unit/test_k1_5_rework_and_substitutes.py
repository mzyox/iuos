"""Check re-entry clocks and prospective slot membership against independent bounded schedules."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
from types import SimpleNamespace
from unittest import TestCase

from iuos.app.what_if_api import WhatIfSession, _plan_rows
from iuos.domain.canonical import _normalize
from iuos.engine import ApprovalCoordinator, CoverageError, SagaWalStore, plan_schedule, verify_plan
from iuos.ring0 import RustRing0Bridge
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph, cut, stamp
from tests.fakes.coverage_mutations import forge
from tests.fakes.industrial import build_fake_bundle
from tests.helpers.exhaustive_oracle import Problem, Slot, Station, Task, Transfer, Unit, feasible, solve
from tests.helpers.rework_cases import record_visits, rework_view
from tests.helpers.substitute_cases import confirm_binding, substitute_problem, substitute_view
from twin_hub.simulation import RunStore


ROOT = Path(__file__).resolve().parents[2]


def candidate(graph, **kwargs):
    return plan_schedule(graph, objective="makespan", approval_lead_seconds=0, **kwargs)


def reentry_problem(view):
    unit, = view["units"]
    order, = view["orders"]
    definitions = {r["operation_id"]: r for r in view["processes"]["operations"]}
    work = []
    for visit in unit["operation_instances"]:
        spec = definitions[visit["operation_id"]]
        stations = tuple(r["resource_id"] for r in view["resources"] if r["role"] in spec["required_roles"])
        work.append(Task(visit["operation_instance_id"], order["order_id"], spec["duration_s"], stations, unit["unit_id"]))
    locked, completed = {}, set()
    for row in view["executions"]:
        task = next(t for t in work if t.id == row["operation_instance_id"])
        start = int((datetime.fromisoformat(row["actual_starts_at"]) - datetime.fromisoformat(view["plant"]["shift_start"])).total_seconds())
        locked[task.id] = Slot(row["resource_id"], start, start + task.duration)
        if row["state"] == "completed":
            completed.add(task.id)
    physical = Unit(unit["unit_id"], order["order_id"], unit["status"], remaining_rework=tuple(t.id for t in work if t.id not in completed))
    return Problem(tuple(work), tuple(Transfer(a.id, b.id) for a, b in zip(work, work[1:])),
                   {r["resource_id"]: Station() for r in view["resources"]}, view["plant"]["horizon_s"],
                   units=(physical,), deadlines={order["order_id"]: order["due_s"]}, hard_deadlines=True, locked_visits=locked)


def preview(view, plan):
    config = SimpleNamespace(plant_namespace=view["plant_namespace"], raw_config={})
    runtime = SimpleNamespace(config=config, operation_lock=RLock(), plans={plan.plan_id: plan},
                              plan_wire_cuts={view["snapshot_id"]: view})
    session = WhatIfSession(runtime, None)
    result = session.create({"plan_id": plan.plan_id})
    return result, session.store.snapshot(plan.snapshot_id)


class ReworkAndSubstitutes(TestCase):
    def test_explicit_reentry_and_locked_rolling_visits_agree_with_the_oracle_and_twin(self):
        for model in (JOB, FLOW):
            for rolling, status in ((False, "rework"), (True, "repair")):
                with self.subTest(model=model, rolling=rolling):
                    view = rework_view(model, status=status, rolling=rolling)
                    if rolling:
                        view["captured_at"] = view["as_of"] = stamp(view, 7)
                        for i, fact in enumerate(view["executions"]):
                            fact["route_version"] = f"actual-version-{i}"
                    graph = checked_graph(view)
                    plan = candidate(graph, as_of=view["as_of"] if rolling else None)
                    cert = verify_plan(plan, graph)
                    self.assertTrue(cert.verified, cert.violations)
                    self.assertTrue(plan.dispatch_executable)
                    problem = reentry_problem(view)
                    schedule = {o.operation_instance_id: Slot(o.resource_ids[0], o.start_s, o.end_s) for o in plan.operations}
                    self.assertTrue(feasible(problem, schedule))
                    self.assertEqual(max(s.end for s in schedule.values()), solve(problem).makespan)
                    bad = forge(graph, plan, "unit_rework_repair")
                    self.assertFalse(verify_plan(bad, graph).verified)
                    self.assertFalse(feasible(problem, {k: s for k, s in schedule.items() if k != "U-inspect-2"}))
                    track = RunStore().create(view, _plan_rows(plan, view))["tracks"]["candidate"]
                    self.assertEqual(track["violations"], [])
                    actual = {r["operation_instance_id"]: (r["start_s"], r["end_s"], r["route_version"]) for r in track["operations"]}
                    offset = 7 if rolling else 0
                    self.assertEqual(actual, {o.operation_instance_id: (o.start_s-offset, o.end_s-offset, o.route_version)
                                              for o in plan.operations})

    def test_missing_rework_route_and_exhausted_route_are_refused(self):
        for model in (JOB, FLOW):
            for status in ("rework", "repair"):
                empty = cut(model, 1)
                empty["units"][0]["status"] = status
                exhausted = record_visits(rework_view(model, status=status), 5)
                self.assertIsNone(solve(reentry_problem(exhausted)))
                for view in (empty, exhausted):
                    with self.subTest(model=model, state=status, route=view["units"][0]["route"]):
                        with self.assertRaises(CoverageError) as failure:
                            candidate(checked_graph(view))
                        self.assertIn("missing_rework_route", failure.exception.unsupported)

    def test_reentry_deadline_below_the_reference_optimum_is_infeasible(self):
        for model in (JOB, FLOW):
            view = rework_view(model)
            view["orders"][0].update(due_s=9, due_at=stamp(view, 9))
            graph = checked_graph(view)
            self.assertIsNone(solve(reentry_problem(view)))
            self.assertEqual(candidate(graph).status, "INFEASIBLE")

    def test_tier_a_and_b_proposals_require_external_confirmation_before_staging(self):
        for model in (JOB, FLOW):
            for tier in ("A", "B"):
                with self.subTest(model=model, tier=tier):
                    view = substitute_view(model, tier)
                    original = deepcopy(view)
                    graph = checked_graph(view)
                    plan = candidate(graph)
                    cert = verify_plan(plan, graph)
                    self.assertTrue(cert.verified, cert.violations)
                    self.assertEqual(plan.makespan_s, solve(substitute_problem(view)).makespan)
                    change, = _normalize(plan.assembly_rebindings)
                    self.assertEqual(change["proposed_bound_unit_ids"], ["battery-01" if tier == "A" else "spare"])
                    self.assertEqual(change["previous_bound_unit_ids"], [] if tier == "A" else ["battery-01"])
                    self.assertEqual(_normalize(plan.pending_external_actions), [dict(change, kind="assembly_rebinding")])
                    self.assertFalse(plan.dispatch_executable)
                    simulation, frozen = preview(view, plan)
                    self.assertEqual((frozen, view), (original, original))
                    self.assertFalse(simulation["tracks"]["candidate"]["violations"])
                    self.assertTrue(simulation["tracks"]["baseline"]["violations"])
                    fresh = checked_graph(confirm_binding(view, change))
                    self.assertEqual(fresh.consistency, "revision_checked")
                    self.assertNotEqual(fresh.capture_id, graph.capture_id)
                    self.assertFalse(verify_plan(plan, fresh).verified)
                    confirmed = candidate(fresh)
                    approved = verify_plan(confirmed, fresh)
                    self.assertTrue(approved.verified, approved.violations)
                    self.assertEqual((confirmed.assembly_rebindings, confirmed.pending_external_actions), ((), ()))
                    self.assertTrue(confirmed.dispatch_executable)
                    self.check_staging(plan, cert, confirmed, approved, fresh)

    def check_staging(self, plan, cert, confirmed, approved, fresh):
        with TemporaryDirectory(dir=ROOT / ".tmp") as folder, RustRing0Bridge() as ring:
            coord = ApprovalCoordinator(build_fake_bundle(), ring, SagaWalStore(Path(folder) / "wal.sqlite3"),
                                        fresh.plant_namespace, sync_graph=lambda *_: fresh)
            coord.register_plan(plan)
            coord.register_cert(cert)
            with self.assertRaisesRegex(ValueError, "executable|rebinding"):
                coord.stage_dispatch(plan.plan_id, cert.cert_id)
            coord.register_plan(confirmed)
            coord.register_cert(approved)
            self.assertEqual(coord.stage_dispatch(confirmed.plan_id, approved.cert_id).status.value, "pending")

    def test_locked_or_started_marriage_proves_shortage_even_with_available_stock(self):
        for model in (JOB, FLOW):
            for tier, started in (("C", False), ("B", True), ("A", True)):
                with self.subTest(model=model, tier=tier, started=started):
                    view = substitute_view(model, tier, mounted=started)
                    self.assertIsNone(solve(substitute_problem(view)))
                    graph = checked_graph(view)
                    plan = candidate(graph)
                    self.assertEqual(plan.status, "INFEASIBLE")
                    self.assertIn("component_shortage", str(plan.infeasibility_explanation["sufficient_conflict_set"]))
                    self.assertFalse(plan.assembly_rebindings)

    def test_global_exclusivity_and_independent_forgery_rejection(self):
        for model in (JOB, FLOW):
            view = substitute_view(model)
            graph = checked_graph(view)
            plan = candidate(graph)
            genuine, = _normalize(plan.assembly_rebindings)
            for changes in ([], [genuine, genuine], [dict(genuine, proposed_bound_unit_ids=["chassis-01"])]):
                raw = dict(plan.flow_result, assembly_rebindings=changes) if plan.flow_result else {}
                forged = replace(plan, assembly_rebindings=changes, pending_external_actions=[
                    dict(r, kind="assembly_rebinding") for r in changes], dispatch_executable=not changes, flow_result=raw)
                cert = verify_plan(forged, graph)
                self.assertFalse(cert.verified, cert)
            second = view["assemblies"][0]["slots"][1]
            second.update(compatible_types=["battery"], bound_unit_ids=[])
            self.assertIsNone(solve(substitute_problem(view)))
            failed = candidate(checked_graph(view))
            self.assertEqual(failed.status, "INFEASIBLE")
            self.assertIn("component_shortage", str(failed.infeasibility_explanation["conflict_set"]))

    def test_substitute_selection_respects_the_marriage_deadline(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = substitute_view(model)
                routed = view["units"][0]
                view["units"].append(dict(deepcopy(routed), unit_id="z-ready-stock", route=[]))
                view["orders"][0].update(due_s=4, due_at=stamp(view, 4))
                graph = checked_graph(view)
                plan = candidate(graph)
                self.assertEqual(plan.status, "OPTIMAL")
                self.assertTrue(verify_plan(plan, graph).verified)
                self.assertEqual((plan.makespan_s, solve(substitute_problem(view)).makespan), (4, 4))
                self.assertEqual(plan.assembly_rebindings[0]["proposed_bound_unit_ids"], ("z-ready-stock",))

    def test_two_parents_cannot_claim_one_unowned_child(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = substitute_view(model)
                kit, = view["assemblies"]
                parent = next(u for u in view["units"] if u["unit_id"] == kit["parent_unit_id"])
                view["units"].append(dict(deepcopy(parent), unit_id="second-body"))
                view["orders"][0]["quantity"] = 2
                second = dict(deepcopy(kit), parent_unit_id="second-body", slots=[deepcopy(kit["slots"][0])])
                view["assemblies"].append(second)
                self.assertIsNone(solve(substitute_problem(view)))
                self.assertEqual(candidate(checked_graph(view)).status, "INFEASIBLE")
                stock = next(u for u in view["units"] if u.get("parent_unit_id") is None and u["unit_kind"] == "subassembly")
                view["units"].append(dict(deepcopy(stock), unit_id="second-battery"))
                graph = checked_graph(view)
                plan = candidate(graph)
                self.assertTrue(verify_plan(plan, graph).verified)
                self.assertEqual(plan.makespan_s, solve(substitute_problem(view)).makespan)
                chosen = [(r["parent_unit_id"], r["proposed_bound_unit_ids"][0]) for r in plan.assembly_rebindings]
                self.assertEqual({parent for parent, _ in chosen}, {"VIN", "second-body"})
                self.assertEqual({uid for _, uid in chosen}, {"battery-01", "second-battery"})
