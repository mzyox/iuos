"""Independent visit-level tamper probes for explicit-slot assembly and reentry."""

from copy import deepcopy
from dataclasses import replace
import json
from unittest import TestCase

from iuos.domain import canonical_json
from iuos.domain.flow_requirements import model_for_graph
from iuos.domain.plan_identity import candidate_id
from iuos.engine._flow_rules import verify_flow_rules
from iuos.engine.flow_dispatch import scheduled_flow_operations
from iuos.engine.solver import plan_schedule
from iuos.engine.verifier import verify_flow_plan, verify_plan
from tests.fakes.slot_assembly_fixture import assembly_cut, assembly_graph, reentry_cut
from tests.fakes.coverage_cases import stamp


def audit_fixture(view):
    graph = assembly_graph(view)
    scene = model_for_graph(graph.planning.flow, graph)
    scene.update(resource_slots={"machine-form": {"A": "type", "B": "type"}}, segment_id="line")
    rows = []
    for i, u in enumerate(view["units"]):
        for j, visit in enumerate(u["operation_instances"]):
            start = 60 * (int(i < 2) if view["assemblies"] else j)
            rows.append(dict(visit, unit=u["unit_id"], slot_id="AB"[i % 2], segment_id="line",
                             start_s=start, end_s=start+60, setup_from="type", setup_to="type", setup_s=0, setup_cost=0))
    rows.sort(key=lambda row: (row["start_s"], row["unit_id"], row["operation_instance_id"]))
    return scene, dict(stages={"machine-form": rows}, makespan_s=120, total_cost=0)


def tamper(graph, plan, change):
    raw = json.loads(canonical_json(plan.flow_result))
    change(raw["stages"]["machine-form"])
    ops = scheduled_flow_operations(graph.planning.flow, raw)
    changed = replace(plan, operations=ops, flow_result=raw)
    return replace(changed, plan_id=candidate_id(changed))


class SlotAssemblyAuditTests(TestCase):
    def test_physical_chronology_and_exact_instances(self):
        for factory in (assembly_cut, reentry_cut):
            scene, raw = audit_fixture(factory())
            report = verify_flow_rules(scene, raw)
            self.assertTrue(report["ok"], report["violations"])
            for field, value in (("slot_id", "B"), ("slot_id", "unknown"), ("segment_id", "foreign"),
                                 ("operation_instance_id", "bad"), ("visit_index", True), ("route_version", "r2"),
                                 ("setup_s", False), ("setup_cost", False)):
                with self.subTest(factory=factory.__name__, field=field, value=value):
                    bad = deepcopy(raw)
                    bad["stages"]["machine-form"][0][field] = value
                    self.assertFalse(verify_flow_rules(scene, bad)["ok"])

    def test_quota_run_history_and_outages_do_not_pool(self):
        scene, raw = audit_fixture(reentry_cut())
        scene["lines"]["machine-form"]["shift_quota"] = 3
        self.assertFalse(verify_flow_rules(scene, raw)["ok"])
        scene["lines"]["machine-form"]["shift_quota"] = None
        scene["run_length_bounds"] = {"machine-form": dict(minimum=3, maximum=4)}
        self.assertFalse(verify_flow_rules(scene, raw)["ok"])
        scene["run_length_bounds"] = {"machine-form": dict(minimum=2, maximum=2)}
        self.assertTrue(verify_flow_rules(scene, raw)["ok"])
        view = reentry_cut()
        scene["slot_windows"] = {"A": [(stamp(view, 59), stamp(view, 61))]}
        self.assertFalse(verify_flow_rules(scene, raw)["ok"])

    def test_option_window_counts_repeated_final_launches_and_excludes_children(self):
        for factory, expected in ((reentry_cut, False), (assembly_cut, True)):
            scene, raw = audit_fixture(factory())
            scene["sliding_window_caps"] = [dict(option="x", window=3, limit=1)]
            for unit in scene["units"]:
                unit["options"] = ["x"]
            self.assertEqual(verify_flow_rules(scene, raw)["ok"], expected)

    def test_each_transfer_needs_the_exact_physical_predecessor(self):
        for factory in (assembly_cut, reentry_cut):
            scene, raw = audit_fixture(factory())
            rows = raw["stages"]["machine-form"]
            for i in (0, 2):
                rows[i]["start_s"], rows[i]["end_s"] = 60-rows[i]["start_s"], 120-rows[i]["start_s"]
            rows.sort(key=lambda row: row["start_s"])
            report = verify_flow_rules(scene, raw)
            self.assertFalse(report["ok"])
            self.assertTrue(any("precedence" in msg or "assembly_kitting" in msg for msg in report["violations"]))

    def certified(self, view, second=0):
        view["captured_at"] = view["as_of"] = stamp(view, second)
        graph = assembly_graph(view)
        plan = plan_schedule(graph, as_of=view["as_of"], objective="makespan")
        self.assertTrue(plan.feasible, plan.status)
        cert = verify_plan(plan, graph)
        self.assertTrue(cert.verified, cert.violations)
        self.assertEqual(cert.smt_status, "UNSAT")
        self.assertFalse(plan.dispatch_executable)
        return graph, plan

    def rejected(self, graph, plan, change):
        bad = tamper(graph, plan, change)
        self.assertFalse(verify_plan(bad, graph).verified)
        direct, audit = verify_flow_plan(bad, graph.planning.flow, graph, bad.flow_result)
        self.assertFalse(direct.verified)
        self.assertFalse(audit["ok"])

    def test_certified_slot_and_route_tampering_in_both_projections(self):
        for factory in (assembly_cut, reentry_cut):
            graph, plan = self.certified(factory())
            for name, value in (("route_version", "old"), ("segment_id", "other"), ("slot_id", "missing"),
                                ("visit_index", 9), ("setup_from", "cold"), ("batch_id", "extra"),
                                ("order_id", "foreign")):
                with self.subTest(factory=factory.__name__, field=name):
                    self.rejected(graph, plan, lambda rows: rows[0].update({name: value}))
            self.rejected(graph, plan, lambda rows: rows[0].update(slot_id=rows[1]["slot_id"]))
            self.rejected(graph, plan, lambda rows: rows.pop())

    def test_slotted_assembly_child_launches_do_not_consume_primary_option_cap(self):
        view = assembly_cut()
        for unit in view["units"]:
            unit["options"] = ["coat"]
        view["processes"]["sliding_window_caps"] = [dict(option="coat", window=3, limit=1)]
        self.certified(view)

    def test_slot_lock_cannot_be_swapped_even_if_both_sequences_remain_feasible(self):
        from tests.unit.test_slot_assembly_cp import locked_visit
        view = reentry_cut(140)
        locked_visit(view, 0, "B", 0)
        graph, plan = self.certified(view, 10)
        def swap(rows):
            for row in rows:
                row["slot_id"] = "B" if row["slot_id"] == "A" else "A"
        self.rejected(graph, plan, swap)

    def test_setup_needs_the_whole_gap_after_a_local_outage(self):
        view = reentry_cut(130)
        view["topology"]["slots"][0].update(initial_setup="cold", unavailable_windows=[[stamp(view, 0), stamp(view, 2)]])
        view["processes"]["sequence_setup"]["form"]["cold"] = {"type": dict(duration_s=8, cost=7)}
        graph, plan = self.certified(view)
        def early(rows):
            target = next(row for row in rows if row["setup_cost"])
            target.update(start_s=9, end_s=69)
        self.rejected(graph, plan, early)

    def test_reentry_current_visit_keeps_the_exact_cross_shift_prefix(self):
        from tests.unit.test_slot_assembly_cp import locked_visit
        for next_slot in ("A", "B"):
            view = reentry_cut(160)
            locked_visit(view, 0, "B", -20, end=4)
            locked_visit(view, 0, next_slot, 5, visit=1)
            graph, plan = self.certified(view, 10)
            uid = view["units"][0]["unit_id"]
            prefix = sorted((op.visit_index, op.slot_id, op.start_s, op.end_s)
                            for op in plan.operations if op.unit_id == uid)
            self.assertEqual(prefix, [(1, "B", -20, 4), (2, next_slot, 5, 65)])
            self.rejected(graph, plan, lambda rows: rows.pop(0))
            self.rejected(graph, plan, lambda rows: rows[0].update(end_s=6))
            self.rejected(graph, plan, lambda rows: rows[0].update(slot_id="A"))

    def test_held_running_visit_has_one_physical_owner(self):
        from tests.unit.test_slot_assembly_cp import locked_visit
        view = reentry_cut(160)
        view["units"][0].update(status="hold", current_position=dict(
            kind="station", ref_id="machine-form", position_index=None, lane_id=None, slot_id="B"))
        locked_visit(view, 0, "B", -5)
        graph, plan = self.certified(view, 10)
        self.assertEqual([(r.slot_id, r.visit_index) for r in plan.operations], [("B", 1), ("A", 1), ("A", 2)])
        self.rejected(graph, plan, lambda rows: rows[-1].update(slot_id="B"))

    def test_transfer_clock_starts_at_specific_child_completion(self):
        scene, raw = audit_fixture(assembly_cut())
        scene["assemblies"][0]["slots"][0]["transfer_lag_s"] = 1
        bad = verify_flow_rules(scene, raw)
        self.assertFalse(bad["ok"])
        self.assertTrue(any("assembly_kitting" in msg for msg in bad["violations"]))
        scene["assemblies"][0]["slots"][0].update(transfer_lag_s=0, max_wait_s=0)
        self.assertTrue(verify_flow_rules(scene, raw)["ok"])

    def test_specific_reentry_marriage_waits_for_its_own_child(self):
        view = assembly_cut(180, 5)
        parent = view["units"][0]
        second = dict(parent["operation_instances"][0], operation_instance_id="form-repeat", visit_index=2)
        parent["route"].append("form-repeat")
        parent["operation_instances"].append(second)
        view["topology"]["segments"][0]["operation_instance_ids"].append("form-repeat")
        view["assemblies"][0]["operation_id"] = "form-repeat"
        operations = view["processes"]["operations"]
        operations.append(dict(operations[0], operation_instance_id="form-repeat", visit_index=2))
        graph, plan = self.certified(view)
        def premature(rows):
            by_unit = {u["unit_id"]: idx for idx, u in enumerate(view["units"])}
            for row in rows:
                index = by_unit[row["unit"]]
                start = [60 * (row["visit_index"] - 1), 60, 120, 0][index]
                row.update(slot_id="AB"[index % 2], start_s=start, end_s=start+60)
            rows.sort(key=lambda row: row["start_s"])
        bad = tamper(graph, plan, premature)
        cert = verify_plan(bad, graph)
        self.assertFalse(cert.verified)
        self.assertTrue(any(v["invariant"] == "assembly_kitting" for v in cert.violations), cert.violations)
