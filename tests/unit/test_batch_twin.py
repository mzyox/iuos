"""Independent simultaneous-processing, occupancy and phase tamper traces."""

from copy import deepcopy
from unittest import TestCase

from tests.fakes.batch_fixture import batch_cut, report
from tests.fakes.coverage_cases import stamp
from twin_hub.simulation.engine import simulate_track
from twin_hub.simulation.equivalence import cut_binding, verify_no_disturbance
from twin_hub.simulation.runs import RunStore


def phase(cut, index=0, start=0, wait=0):
    batch = cut["topology"]["batches"][index]
    row = {key: batch[key] for key in ("batch_id", "resource_id", "recipe_family", "stock_uom", "member_instance_ids")}
    return dict(row, segment_id="line", handling_resource_id="handler", load_start_s=start, load_end_s=start+3,
                start_s=start+3, end_s=start+13, unload_start_s=start+13+wait, release_s=start+15+wait)


def plan_rows(cut, phases):
    by_id = {iid: b for b in phases for iid in b["member_instance_ids"]}
    rows = []
    free = 0
    for unit in cut["units"]:
        visit, *rest = unit["operation_instances"]
        b = by_id[visit["operation_instance_id"]]
        rows.append(dict(visit, order_id=unit["order_id"], resource_ids=[b["resource_id"]], segment_id="line",
                         batch_id=b["batch_id"], start_s=b["start_s"], end_s=b["end_s"], quantity=1, batch_phase=b))
        for step in rest:
            free = max(free, b["release_s"])
            rows.append(dict(step, order_id=unit["order_id"], resource_ids=["machine-finish"], segment_id="line",
                             batch_id="", start_s=free, end_s=free+4, quantity=1))
            free += 4
    return rows


def proof(cut, phases):
    batches = {b["batch_id"]: b["cycle"] for b in cut["topology"]["batches"]}
    rows = plan_rows(cut, phases)
    for row in rows:
        detail = row.pop("batch_phase", {})
        row["release_s"] = detail.get("release_s", row["end_s"])
        row["locked"] = bool(detail and batches[row["batch_id"]]["state"] != "formed")
    return deepcopy(dict(binding=cut_binding(cut), selected_order_ids=[o["order_id"] for o in cut["orders"]],
                         operations=rows, material_lot_allocations=[], buffer_events=[], batches=phases))


class BatchTwinTests(TestCase):
    def test_half_open_handler_and_common_process_clock(self):
        cut = batch_cut(groups=2)
        phases = [phase(cut), phase(cut, 1, 3)]
        rows = plan_rows(cut, phases)
        marked = deepcopy((cut, rows))
        trace = simulate_track(cut, rows[::-1], {})
        self.assertEqual((cut, rows), marked)
        self.assertEqual(len(trace["batches"]), 2)
        self.assertEqual(len(trace["operations"]), 4)
        handling = sorted((r["start_s"], r["end_s"]) for r in trace["intervals"] if r["resource_id"] == "handler")
        self.assertEqual(handling, [(0, 3), (3, 6), (13, 15), (16, 18)])
        result = verify_no_disturbance(cut, proof(cut, phases))
        self.assertTrue(result["passed"], result)
        phases[1] = phase(cut, 1, 2)
        self.assertFalse(verify_no_disturbance(cut, proof(cut, phases))["passed"])

    def test_tampered_member_visit_identity_or_phase_cannot_replay(self):
        cut = batch_cut()
        expected = proof(cut, [phase(cut)])
        for group, field, value in (("operations", "end_s", 12), ("operations", "batch_id", "foreign"),
                                    ("operations", "route_version", "wrong"), ("operations", "visit_index", True),
                                    ("operations", "release_s", 13), ("batches", "release_s", 14),
                                    ("batches", "load_end_s", 2), ("batches", "member_instance_ids", []),
                                    ("batches", "recipe_family", "wrong"), ("batches", "handling_resource_id", "other")):
            changed = deepcopy(expected)
            changed[group][0][field] = value
            with self.subTest(group=group, field=field):
                self.assertFalse(verify_no_disturbance(cut, changed)["passed"])

    def test_failed_short_or_mutated_batch_is_not_open_for_reformation(self):
        for kind in ("failed", "digest", "short", "duplicate", "recipe"):
            cut = batch_cut()
            batch = cut["topology"]["batches"][0]
            if kind == "failed":
                batch["cycle"]["state"] = "failed"
            elif kind == "digest":
                batch["cycle"]["membership_sha256"] = "0" * 64
            elif kind == "short":
                batch["cycle"]["min_load"] = 3
            elif kind == "duplicate":
                batch["member_instance_ids"][1] = batch["member_instance_ids"][0]
            else:
                cut["units"][0]["attributes"]["form"] = "other"
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                simulate_track(cut, [], {})

    def test_wait_begins_at_process_end_and_not_release(self):
        cut = batch_cut(suffix=True)
        cut["processes"]["operations"][-1]["parameters"]["max_wait_s"] = 6
        self.assertTrue(verify_no_disturbance(cut, proof(cut, [phase(cut)]))["passed"])
        rows = plan_rows(cut, [phase(cut, wait=1)])
        trace = simulate_track(cut, rows, {})
        self.assertEqual([v["wait_s"] for v in trace["violations"] if v["rule"] == "max_wait_s"], [7])
        self.assertFalse(verify_no_disturbance(cut, proof(cut, [phase(cut, wait=1)]))["passed"])

    def test_whole_windows_and_interrupted_handler(self):
        cut = batch_cut()
        b = cut["topology"]["batches"][0]
        b["cycle"]["load_windows_s"] = [[0, 2], [6, 12]]
        b["cycle"]["unload_windows_s"] = [[19, 20], [21, 30]]
        trace = simulate_track(cut, [], {})
        self.assertEqual((trace["batches"][0]["load_start_s"], trace["batches"][0]["release_s"]), (6, 23))
        outage = dict(resource_id="handler", start_s=21, end_s=24)
        changed = simulate_track(cut, [], dict(ad_hoc_unavailable_windows=[outage]))
        self.assertEqual(changed["batches"][0]["release_s"], 26)

    def test_opening_immutable_prefix_and_negative_clock(self):
        for state, at, start, wait in (("loading", 2, 0, 0), ("running", 7, 0, 0), ("running", 0, -5, 0),
                                       ("running", 19, 0, 7), ("unloading", 14, 0, 0), ("completed", 16, 0, 0)):
            with self.subTest(state=state, at=at):
                cut = batch_cut()
                report(cut, state, start=start, wait=wait, waiting=bool(wait))
                cut["as_of"] = stamp(cut, at)
                phases = [phase(cut, start=start, wait=wait)]
                result = verify_no_disturbance(cut, proof(cut, phases))
                self.assertTrue(result["passed"], result)
                changed = proof(cut, [phase(cut, start=start+1, wait=wait)])
                self.assertFalse(verify_no_disturbance(cut, changed)["passed"])

    def test_raw_phase_recipe_and_catalog_drift_are_rejected(self):
        for field in ("handler", "wrong_phase", "role", "duration", "predecessor", "extra_parameter", "quota"):
            cut = batch_cut(suffix=True)
            rows = plan_rows(cut, [phase(cut)])
            if field == "handler":
                rows[0]["batch_phase"]["handling_resource_id"] = "other"
            if field == "wrong_phase":
                rows[0]["batch_phase"]["end_s"] -= 1
            if field == "role":
                cut["resources"][0]["role"] = "other"
            if field == "duration":
                cut["processes"]["operations"][0]["duration_s"] += 1
            if field == "predecessor":
                cut["processes"]["operations"][1]["predecessor_ids"] = []
            if field == "extra_parameter":
                cut["processes"]["operations"][1]["parameters"]["unmodeled"] = 3
            if field == "quota":
                cut["resources"][1]["shift_quota"] = 3
            with self.subTest(field=field), self.assertRaises(ValueError):
                simulate_track(cut, rows, {})

    def test_frame_records_one_machine_occupancy_and_every_physical_member(self):
        cut = batch_cut()
        rows = plan_rows(cut, [phase(cut, wait=5)])
        store = RunStore()
        run = store.create(cut, rows)
        self.assertEqual(run["tracks"]["candidate"]["batches"][0]["release_s"], 20)
        for at, expected in ((1, "setup"), (3, "running"), (14, "blocked"), (19, "setup"), (20, "idle")):
            frame = store.frame(run["run_id"], offset_s=at)["candidate"]
            machine = next(r for r in frame["stations"] if r["resource_id"] == "machine-form")
            self.assertEqual(machine["state"], expected)
            self.assertEqual(len(machine["occupants"]), 0 if at == 20 else 2)
            self.assertEqual(frame["current_wip"], 0 if at == 20 else 2)

    def test_oven_stays_reserved_during_delayed_unload_and_until_release(self):
        from tests.fakes.batch_fixture import membership

        cut = batch_cut(2)
        first, other = cut["topology"]["batches"]
        other["resource_id"] = first["resource_id"]
        other["cycle"]["membership_sha256"] = membership(other)
        report(cut, "running", waiting=True)
        first["cycle"]["unload_windows_s"] = [[20, 26]]
        cut["as_of"] = stamp(cut, 14)
        phases = [phase(cut, wait=7), phase(cut, 1, 22)]
        result = verify_no_disturbance(cut, proof(cut, phases))
        self.assertTrue(result["passed"], result)
        phases[1] = phase(cut, 1, 16)
        self.assertFalse(verify_no_disturbance(cut, proof(cut, phases))["passed"])

    def test_due_date_and_piece_quota_check_the_final_release(self):
        cut = batch_cut()
        cut["orders"][0].update(due_s=14, due_at=stamp(cut, 14))
        cut["resources"][0]["shift_quota"] = 1
        trace = simulate_track(cut, [], {})
        self.assertEqual({r["rule"] for r in trace["violations"]}, {"shift_quota", "hard_deadline"})
        self.assertFalse(verify_no_disturbance(cut, proof(cut, [phase(cut)]))["passed"])

    def test_solver_transport_and_independent_replay_agree_across_phase_prefixes(self):
        from tests.fakes.batch_fixture import candidate
        from iuos.app.what_if_api import _plan_rows

        for state, at in (("formed", 0), ("loading", 2), ("running", 7), ("unloading", 14), ("completed", 16)):
            for suffix in (True, False):
                with self.subTest(state=state, suffix=suffix):
                    cut = batch_cut(groups=2, suffix=suffix)
                    report(cut, state)
                    plan = candidate(cut, at)
                    self.assertTrue(plan.feasible, plan.status)
                    rows = _plan_rows(plan, cut)
                    phases = {r["batch_id"]: r["batch_phase"] for r in rows if r["batch_id"]}
                    self.assertEqual(len(phases), 2)
                    trace = simulate_track(cut, rows, {})
                    self.assertEqual(max(0, max(r["release_s"] for r in trace["operations"])), plan.makespan_s)
                    expected = proof(cut, list(phases.values()))
                    index = {r["operation_instance_id"]: r for r in rows}
                    for v in expected["operations"]:
                        if not v["batch_id"]:
                            row = index[v["operation_instance_id"]]
                            v.update(start_s=row["start_s"], end_s=row["end_s"], release_s=row["end_s"])
                    result = verify_no_disturbance(cut, expected)
                    self.assertTrue(result["passed"], result)

    def test_stale_actual_state_and_short_dispatch_payload_rejected(self):
        cut = batch_cut()
        report(cut, "loading")
        cut["as_of"] = stamp(cut, 3)
        with self.assertRaises(ValueError):
            simulate_track(cut, [], {})
        cut = batch_cut()
        rows = plan_rows(cut, [phase(cut)])
        for row in rows:
            row["batch_phase"] = {k: row["batch_phase"][k] for k in
                                  ("batch_id", "load_start_s", "start_s", "unload_start_s")}
        with self.assertRaises(ValueError):
            simulate_track(cut, rows, {})
