"""Independent slot replay traces for assembly trees and repeated physical visits."""

from copy import deepcopy
from unittest import TestCase

from tests.fakes.slot_assembly_fixture import assembly_cut, reentry_cut
from tests.fakes.coverage_cases import stamp
from twin_hub.simulation.engine import simulate_track
from twin_hub.simulation.equivalence import cut_binding, verify_no_disturbance


def assignments(cut):
    rows = []
    for index, unit in enumerate(cut["units"]):
        for visit in unit["operation_instances"]:
            first = unit["unit_kind"] == "subassembly" if cut["assemblies"] else visit["visit_index"] == 1
            start = 0 if first else 60
            rows.append(dict(visit, order_id=unit["order_id"], resource_ids=["machine-form"],
                             slot_id="AB"[index % 2], segment_id="line", start_s=start, end_s=start + 60))
    return rows


def reference(cut, rows):
    return dict(binding=cut_binding(cut), selected_order_ids=[cut["orders"][0]["order_id"]],
                material_lot_allocations=[], buffer_events=[],
                operations=[dict(r, release_s=r["end_s"], locked=r.get("locked", False)) for r in rows])


def report(cut, row, end=None):
    identity = {k: v for k, v in row.items() if k not in ("start_s", "end_s", "resource_ids", "locked")}
    fact = dict(identity, execution_id="execution-" + row["operation_instance_id"], resource_id="machine-form",
                state="running", actual_starts_at=stamp(cut, row["start_s"]), starts_at=stamp(cut, row["start_s"]),
                ends_at=stamp(cut, row["end_s"]), completed_quantity=0)
    if end is not None:
        fact.update(state="completed", actual_ends_at=stamp(cut, end), completed_quantity=1)
    cut["executions"].append(fact)
    row["locked"] = True


class SlotAssemblyTwinTests(TestCase):
    def test_full_visit_identity_survives_reentry_and_assembly(self):
        for make in (reentry_cut, assembly_cut):
            cut = make()
            rows = assignments(cut)[::-1]
            before = deepcopy((cut, rows))
            trace = simulate_track(cut, rows, {})
            self.assertEqual((cut, rows), before)
            expected = {r["operation_instance_id"]: r for r in rows}
            self.assertEqual(len(trace["operations"]), 4)
            for group in ("operations", "events", "intervals"):
                for row in trace[group]:
                    visit = expected[row["operation_instance_id"]]
                    for key in ("unit_id", "route_version", "visit_index", "operation_id", "slot_id", "segment_id"):
                        self.assertEqual(row[key], visit[key])
            result = verify_no_disturbance(cut, reference(cut, rows))
            self.assertTrue(result["passed"], result)

    def test_final_launch_window_includes_each_primary_reentry_but_no_component(self):
        for make, count in ((reentry_cut, 3), (assembly_cut, 1)):
            cut = make()
            for u in cut["units"]:
                u["options"] = ["opt"]
            cut["processes"]["sliding_window_caps"] = [dict(option="opt", window=2, limit=1)]
            ids = sorted(u["unit_id"] for u in cut["units"] if u["unit_kind"] == "primary") * 2
            rows = assignments(cut)
            cut["units"].reverse()
            trace = simulate_track(cut, rows[::-1], {})
            self.assertEqual([v["unit_ids"] for v in trace["violations"]], [ids[i:i+2] for i in range(count)])

    def test_transfer_lag_and_window_use_actual_child_terminal(self):
        cut = assembly_cut(140)
        rows = assignments(cut)
        cut["assemblies"][0]["slots"][0].update(transfer_lag_s=3, max_wait_s=5)
        rows[0].update(start_s=63, end_s=123)
        self.assertTrue(verify_no_disturbance(cut, reference(cut, rows))["passed"])
        rows[0].update(start_s=60, end_s=120)
        self.assertFalse(verify_no_disturbance(cut, reference(cut, rows))["passed"])
        rows[0].update(start_s=66, end_s=126)
        self.assertFalse(verify_no_disturbance(cut, reference(cut, rows))["passed"])

    def test_corrupted_physical_identity_and_kit_never_replay(self):
        for make in (assembly_cut, reentry_cut):
            cut = make()
            for key, val in (("unit_id", "foreign"), ("operation_id", "foreign"), ("route_version", "wrong"),
                             ("visit_index", 7), ("operation_instance_id", "bad"), ("segment_id", "foreign"),
                             ("slot_id", "component"), ("resource_ids", ["foreign"])):
                rows = assignments(cut)
                rows[-1][key] = val
                self.assertFalse(verify_no_disturbance(cut, reference(cut, rows))["passed"], key)
        for field, val in (("bound_unit_ids", ["component-1"]), ("compatible_types", ["other"])):
            cut = assembly_cut()
            cut["assemblies"][0]["slots"][0][field] = val
            self.assertFalse(verify_no_disturbance(cut, reference(cut, assignments(cut)))["passed"])
        cut = assembly_cut()
        cut["assemblies"][0]["kitting_ready"] = False
        self.assertFalse(verify_no_disturbance(cut, reference(cut, assignments(cut)))["passed"])

    def test_missing_predecessor_cannot_be_hidden_by_locked_actuals(self):
        for make in (assembly_cut, reentry_cut):
            cut = make(180)
            rows = assignments(cut)
            downstream = rows[0] if cut["assemblies"] else rows[1]
            downstream.update(start_s=0, end_s=60)
            report(cut, downstream, end=60)
            cut["as_of"] = stamp(cut, 60)
            with self.assertRaises(ValueError):
                simulate_track(cut, rows, {})

    def test_setup_is_charged_on_the_slot_of_each_reentry(self):
        cut = reentry_cut(130)
        cut["topology"]["slots"][0]["initial_setup"] = "cold"
        cut["processes"]["sequence_setup"]["form"]["cold"] = {"type": dict(duration_s=2, cost=5)}
        rows = assignments(cut)
        for row in rows:
            if row["slot_id"] == "A":
                row.update(start_s=row["start_s"] + 2, end_s=row["end_s"] + 2)
        trace = simulate_track(cut, rows, {})
        self.assertEqual([(r["slot_id"], r["visit_index"], r["setup_cost"]) for r in trace["operations"]],
                         [("A", 1, 5), ("A", 2, 0), ("B", 1, 0), ("B", 2, 0)])
        rows[0].update(setup_start_s=0, setup_from="cold", setup_to="type", setup_s=2, setup_cost=5)
        self.assertTrue(verify_no_disturbance(cut, reference(cut, rows))["passed"])

    def test_held_visit_is_locked_evidence_but_never_a_forecast_completion(self):
        for completed in (True, False):
            cut = reentry_cut(180)
            cut["units"][0].update(status="hold", current_position=dict(kind="station", ref_id="machine-form",
                                                                       slot_id="A"))
            rows = assignments(cut)
            report(cut, rows[0], end=60 if completed else None)
            cut["as_of"] = stamp(cut, 60 if completed else 0)
            selected = [rows[0], *rows[2:]]
            if completed:
                for row in selected[1:]:
                    row.update(start_s=row["start_s"] + 60, end_s=row["end_s"] + 60)
            result = verify_no_disturbance(cut, reference(cut, selected))
            self.assertTrue(result["passed"], result)
            trace = simulate_track(cut, selected, {})
            self.assertFalse(any(e["kind"] == "unit_complete" and e["unit_id"] == rows[0]["unit_id"]
                                 for e in trace["events"]))
            self.assertFalse(verify_no_disturbance(cut, reference(cut, selected[1:]))["passed"])
            selected[0]["end_s"] += 1
            self.assertFalse(verify_no_disturbance(cut, reference(cut, selected))["passed"])

    def test_ambiguous_marriage_and_ineligible_first_stage_are_rejected(self):
        cut = assembly_cut()
        unit = cut["units"][0]
        second = dict(unit["operation_instances"][0], operation_instance_id="extra", visit_index=2)
        unit["operation_instances"].append(second)
        unit["route"].append("form")
        cut["topology"]["segments"][0]["operation_instance_ids"].append("extra")
        with self.assertRaises(ValueError):
            simulate_track(cut, assignments(cut), {})
        cut = reentry_cut()
        cut["units"][0]["attributes"]["form"] = "other"
        cut["processes"]["sequence_setup"]["form"]["type"]["other"] = dict(duration_s=0, cost=0)
        with self.assertRaises(ValueError):
            simulate_track(cut, assignments(cut), {})

    def test_explicit_marriage_instance_binds_only_the_declared_visit(self):
        cut = assembly_cut(180, 5)
        unit = cut["units"][0]
        second = dict(unit["operation_instances"][0], operation_instance_id="join-again", visit_index=2)
        unit["operation_instances"].append(second)
        unit["route"].append("form")
        cut["topology"]["segments"][0]["operation_instance_ids"].append("join-again")
        cut["assemblies"][0]["operation_id"] = "join-again"
        rows = assignments(cut)
        rows[0].update(start_s=0, end_s=60)
        rows[1].update(start_s=120, end_s=180)
        rows[3].update(start_s=60, end_s=120)
        result = verify_no_disturbance(cut, reference(cut, rows))
        self.assertTrue(result["passed"], result)

    def test_actual_cp_projection_runs_without_passing_reference_end_times(self):
        from iuos.app.what_if_api import _plan_rows
        from iuos.engine.solver import plan_schedule
        from tests.fakes.slot_assembly_fixture import assembly_graph

        for make in (assembly_cut, reentry_cut):
            cut = make()
            plan = plan_schedule(assembly_graph(cut), as_of=cut["as_of"], objective="makespan")
            self.assertTrue(plan.feasible)
            hints = _plan_rows(plan, cut)
            trace = simulate_track(cut, hints, {})
            expected = {row["operation_instance_id"]: row["slot_id"] for row in hints}
            self.assertEqual({row["operation_instance_id"]: row["slot_id"] for row in trace["operations"]}, expected)
            keys = ("order_id", "operation_id", "operation_instance_id", "unit_id", "visit_index",
                    "route_version", "resource_ids", "slot_id", "segment_id", "start_s", "end_s")
            rows = [{k: row[k] for k in keys} for row in hints]
            result = verify_no_disturbance(cut, reference(cut, rows))
            self.assertTrue(result["passed"], result)

    def test_implicit_single_capacity_parent_does_not_need_a_slotted_setup_matrix(self):
        cut = reentry_cut(240)
        parent = dict(deepcopy(cut["resources"][0]), resource_id="aux", role="aux", capacity=1)
        parent.pop("initial_setup")
        cut["resources"].append(parent)
        process = cut["processes"]
        process["operations"].append(dict(process["operations"][0], operation_id="aux", required_roles=["aux"],
                                          predecessor_ids=["form"]))
        rows = assignments(cut)
        for index, unit in enumerate(cut["units"]):
            vid = "aux/" + unit["unit_id"]
            visit = dict(unit["operation_instances"][0], operation_id="aux", operation_instance_id=vid)
            unit["route"].append("aux")
            unit["operation_instances"].append(visit)
            cut["topology"]["segments"][0]["operation_instance_ids"].append(vid)
            rows.append(dict(visit, order_id=unit["order_id"], resource_ids=["aux"], start_s=120 + index * 60,
                             end_s=180 + index * 60))
        result = verify_no_disturbance(cut, reference(cut, rows))
        self.assertTrue(result["passed"], result)
