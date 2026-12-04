"""Slot certificates must survive an independent, fully re-projected tamper check."""
import json
from dataclasses import replace
from unittest import TestCase

from iuos.adapters.southbound_graph import graph_from_cut
from iuos.domain import canonical_json
from iuos.domain.flow_requirements import model_for_graph
from iuos.domain.plan_identity import candidate_id
from iuos.engine._flow_rules import verify_flow_rules
from iuos.engine.flow_dispatch import scheduled_flow_operations
from iuos.engine.verifier import verify_flow_plan, verify_plan
from tests.fakes.coverage_cases import stamp
from tests.unit.test_slot_progress import hold, progress_cut, report, schedule


def rewrite(graph, plan, mutate):
    raw = json.loads(canonical_json(plan.flow_result))
    mutate(raw["stages"]["machine-form"])
    operations = scheduled_flow_operations(graph.planning.flow, raw)
    edited = replace(plan, flow_result=raw, operations=operations)
    return replace(edited, plan_id=candidate_id(edited))


def swap(rows):
    for row in rows:
        row["slot_id"] = "B" if row["slot_id"] == "A" else "A"


class SlotVerificationTests(TestCase):
    def certified(self, view, second=0):
        plan = schedule(view, second)
        graph = graph_from_cut(view, 78, 10)
        self.assertTrue(plan.feasible, plan.status)
        cert = verify_plan(plan, graph)
        self.assertTrue(cert.verified, cert.violations)
        direct, audit = verify_flow_plan(plan, graph.planning.flow, graph, plan.flow_result)
        self.assertTrue(direct.verified, audit["violations"])
        return graph, plan

    def rejected(self, graph, plan):
        cert = verify_plan(plan, graph)
        self.assertFalse(cert.verified)
        self.assertTrue(cert.violations)
        direct, audit = verify_flow_plan(plan, graph.planning.flow, graph, plan.flow_result)
        self.assertFalse(direct.verified)
        self.assertFalse(audit["ok"])

    def test_raw_audit_checks_slot_outages_and_half_open_boundaries(self):
        view = progress_cut(120)
        graph, plan = self.certified(view)
        model = model_for_graph(graph.planning.flow, graph)
        model["slot_windows"]["A"] = [[stamp(view, 60), stamp(view, 90)]]
        self.assertTrue(verify_flow_rules(model, plan.flow_result)["ok"])
        model["slot_windows"]["A"] = [[stamp(view, 59), stamp(view, 90)]]
        self.assertFalse(verify_flow_rules(model, plan.flow_result)["ok"])

    def test_release_allows_new_work_and_hold_rejects_otherwise_legal_assignment(self):
        view = progress_cut()
        hold(view, 0, "B")
        graph, plan = self.certified(view)
        self.rejected(graph, rewrite(graph, plan, swap))
        view["units"][0].update(status="normal", current_position=None)
        self.certified(view)

    def test_locked_slot_preserved_even_with_no_collision(self):
        for end in (None, 15):
            with self.subTest(end=end):
                view = progress_cut()
                report(view, end=end)
                graph, plan = self.certified(view, 15)
                self.rejected(graph, rewrite(graph, plan, swap))

    def test_cross_shift_actual_is_exact(self):
        view = progress_cut()
        report(view, start=-15)
        graph, plan = self.certified(view)
        self.rejected(graph, rewrite(graph, plan, lambda rows: rows[0].update(start_s=-14)))

    def test_isolated_running_hold_has_one_occupant_and_no_reassignment(self):
        view = progress_cut()
        hold(view, 0, "B")
        report(view, slot="B")
        graph, plan = self.certified(view, 15)
        self.rejected(graph, rewrite(graph, plan, swap))

    def test_identity_is_typed_and_bound_to_the_input(self):
        graph, plan = self.certified(progress_cut())
        for field, value in (("visit_index", 2), ("route_version", "other"), ("operation_instance_id", "other"),
                             ("segment_id", "other"), ("setup_cost", 1), ("setup_from", "other")):
            with self.subTest(field=field):
                self.rejected(graph, rewrite(graph, plan, lambda rows: rows[0].update({field: value})))

    def test_public_verification_cannot_replace_source_or_omit_raw_schedule(self):
        graph, plan = self.certified(progress_cut())
        for scene, raw in (({}, plan.flow_result), (graph.planning.flow, {})):
            self.assertFalse(verify_flow_plan(plan, scene, graph, raw)[0].verified)
        self.rejected(graph, replace(plan, dispatch_executable=True))
        self.rejected(graph, replace(plan, plan_id="other"))

    def test_actual_is_the_setup_predecessor_even_when_no_longer_scheduled(self):
        view = progress_cut(140)
        view["resources"][0]["capabilities"].append("blue")
        view["units"][0].update(status="hold", attributes={"form": "blue"})
        setup = view["processes"]["sequence_setup"]["form"]
        setup["type"]["blue"] = dict(duration_s=5, cost=3)
        setup["blue"] = dict(type=dict(duration_s=7, cost=9), blue=dict(duration_s=0, cost=0))
        report(view, slot="B", end=30)
        view["topology"]["slots"][0]["unavailable_windows"] = [[stamp(view, 0), stamp(view, 140)]]
        graph, plan = self.certified(view, 30)
        pending, = plan.operations
        self.assertEqual((pending.slot_id, pending.start_s, plan.total_cost), ("B", 37, 9))
        self.rejected(graph, rewrite(graph, plan, lambda rows: rows[0].update(setup_from="type", setup_s=0)))
        self.rejected(graph, rewrite(graph, plan, lambda rows: rows[0].update(start_s=36, end_s=96)))

    def test_locked_completion_releases_at_exact_end(self):
        view = progress_cut()
        report(view, slot="A", end=20)
        view["topology"]["slots"][1]["unavailable_windows"] = [[stamp(view, 0), stamp(view, 90)]]
        graph, plan = self.certified(view, 20)
        self.assertEqual([op.start_s for op in plan.operations], [0, 20])
        self.rejected(graph, rewrite(graph, plan, lambda rows: rows[0].update(end_s=19)))

    def test_run_length_cannot_be_pooled_between_slots(self):
        view = progress_cut(120)
        view["processes"]["run_length_bounds"] = {"machine-form": dict(minimum=2, maximum=2)}
        graph, plan = self.certified(view)
        self.assertEqual(len({op.slot_id for op in plan.operations}), 1)
        self.rejected(graph, rewrite(graph, plan, lambda rows: swap(rows[1:])))

    def test_fully_deferred_plan_still_checks_physical_occupancy(self):
        view = progress_cut(120)
        hold(view, 0, "B")
        hold(view, 1, "B")
        plan = schedule(view)
        graph = graph_from_cut(view, 78, 10)
        self.assertFalse(verify_plan(plan, graph).verified)
