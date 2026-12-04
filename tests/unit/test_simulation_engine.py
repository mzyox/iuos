import unittest

from twin_hub.simulation.engine import simulate_track


STAMP = "2026-03-04T10:00:00+00:00"


def snapshot(count=2):
    resources = [dict(resource_id=rid, role=rid, state="idle", capacity=1)
                 for rid in ("mill", "tool")]
    operations = [dict(operation_id="cut", required_roles=["mill", "tool"],
                       predecessor_ids=[], duration_s=10)]
    units = [dict(unit_id=str(i), order_id="work", route=["cut"], status="normal",
                  unit_kind="primary", attributes={}, options=[]) for i in range(count)]
    return dict(as_of=STAMP, plant=dict(shift_start=STAMP, horizon_s=40,
                planning_model="discrete_job_shop"), resources=resources, units=units,
                orders=[dict(order_id="work", quantity=count)], buffers=[], assemblies=[],
                materials=dict(supplies=[], requirements=[]), executions=[],
                processes=dict(operations=operations))


class SimulationEngineTests(unittest.TestCase):
    def test_conflicting_mes_actuals_cannot_create_extra_capacity(self):
        cut = snapshot(2)
        cut["executions"] = [dict(unit_id=uid, order_id="work", operation_id="cut", state="running",
                                  actual_starts_at=STAMP, resource_id="mill") for uid in ("0", "1")]
        with self.assertRaisesRegex(ValueError, "occupancy exceeds capacity"):
            simulate_track(cut, [], {})

    def test_shared_fixture_and_interrupted_progress(self):
        cut = snapshot()
        cut["resources"][0]["capacity"] = 2
        assumptions = dict(ad_hoc_unavailable_windows=[
            dict(resource_id="tool", start_s=2, end_s=5)])
        raw = simulate_track(cut, [], assumptions)
        self.assertEqual([(r["start_s"], r["end_s"]) for r in raw["operations"]],
                         [(0, 13), (13, 23)])
        self.assertEqual({tuple(r["resource_ids"]) for r in raw["operations"]}, {("mill", "tool")})
        self.assertEqual(sum(i["end_s"] - i["start_s"] for i in raw["intervals"]
                             if i["resource_id"] == "tool" and i["state"] == "running"), 20)

    def test_locked_running_and_completed_operations(self):
        cut = snapshot(3)
        cut["executions"] = [
            dict(unit_id="0", order_id="work", operation_id="cut", state="completed",
                 actual_starts_at="2026-03-04T09:59:40+00:00",
                 actual_ends_at="2026-03-04T09:59:50+00:00", resource_id="mill"),
            dict(unit_id="1", order_id="work", operation_id="cut", state="running",
                 actual_starts_at="2026-03-04T09:59:57+00:00", resource_id="mill")]
        raw = simulate_track(cut, [], {})
        self.assertEqual([(r["start_s"], r["end_s"]) for r in raw["operations"]],
                         [(-20, -10), (-3, 7), (7, 17)])

    def test_run_bounds_and_window_caps(self):
        cut = snapshot(3)
        cut["processes"].update(sequence_setup={"cut": {"x": {"y": {"duration_s": 3}}}},
                                run_length_bounds={"mill": {"minimum": 1, "maximum": 1}},
                                sliding_window_caps=[dict(option="extra", window=2, limit=1)])
        for unit, kind in zip(cut["units"], ["x", "x", "y"]):
            unit.update(attributes={"cut": kind}, options=["extra"])
        raw = simulate_track(cut, [], {})
        self.assertEqual([r["end_s"] for r in raw["operations"]], [10, 20, 33])
        self.assertEqual({v["rule"] for v in raw["violations"]},
                         {"run_length_bounds", "sliding_window_caps"})

    def test_implicit_resource_and_hot_machine(self):
        cut = snapshot(1)
        op = cut["processes"]["operations"][0]
        op.update(required_roles=[], required_capabilities=["rough"])
        for resource in cut["resources"]:
            resource["capabilities"] = ["rough"]
        cut["resources"][0]["metrics"] = {"spindle_temp_c": 95}
        track = simulate_track(cut, [], {})
        self.assertEqual(track["operations"][0]["resource_ids"], ["tool"])
        self.assertEqual(track["terminal_intervals"][0]["state"], "down")

    def test_suspended_setup_retains_occupancy_until_processing_can_begin(self):
        cut = snapshot(1)
        cut["processes"]["sequence_setup"] = {"cut": {"old": {"new": {"duration_s": 5}}}}
        cut["resources"][0]["initial_setup"] = "old"
        cut["units"][0]["attributes"] = {"cut": "new"}
        assumptions = dict(ad_hoc_unavailable_windows=[dict(resource_id="mill", start_s=5, end_s=7)])
        track = simulate_track(cut, [], assumptions)
        self.assertEqual((track["operations"][0]["start_s"], track["operations"][0]["end_s"]), (7, 17))
        self.assertEqual([(s["resource_id"], s["start_s"], s["end_s"]) for s in track["reservations"]
                          if s["state"] == "interrupted"],
                         [("mill", 5, 7), ("tool", 5, 7)])
        self.assertEqual([(i["resource_id"], i["start_s"], i["end_s"]) for i in track["intervals"]
                          if i["state"] == "setup"], [("mill", 0, 5)])
        self.assertEqual([s["resource_id"] for s in track["reservations"] if s["state"] == "setup_wait"], ["tool"])

    def test_held_unit_reserves_frozen_station(self):
        cut = snapshot()
        cut["units"][0].update(status="repair", current_position={"kind": "station", "ref_id": "mill"})
        raw = simulate_track(cut, [], {})
        self.assertEqual([r["start_s"] for r in raw["operations"]], [None, None])
        self.assertEqual([s["unit_id"] for s in raw["terminal_reservations"]], ["0"])

    def test_locked_fixture_and_remaining_duration_come_from_frozen_cut(self):
        cut = snapshot(1)
        cut["resources"].append(dict(resource_id="new-tool", role="tool", state="idle", capacity=1))
        cut["resources"][0]["unavailable_windows"] = [
            ["2026-03-04T09:59:54+00:00", "2026-03-04T09:59:56+00:00"]]
        base = dict(unit_id="0", order_id="work", operation_id="cut", resource_ids=["mill", "tool"])
        cut["schedules"] = [base]
        cut["executions"] = [dict(unit_id="0", order_id="work", operation_id="cut", state="running",
                                  actual_starts_at="2026-03-04T09:59:52+00:00", resource_id="mill")]
        row = simulate_track(cut, [dict(base, resource_ids=["mill", "new-tool"])], {})["operations"][0]
        self.assertEqual(row["resource_ids"], ["mill", "tool"])
        self.assertEqual((row["start_s"], row["end_s"]), (-8, 4))

    def test_midshift_calendar_break_and_horizon_override(self):
        cut = snapshot(1)
        cut["as_of"] = "2026-03-04T10:01:40+00:00"
        cut["plant"].update(horizon_s=1000, shift_calendar=[
            dict(start_s=0, end_s=10), dict(start_s=100, end_s=1000)])
        cut["processes"]["operations"][0]["duration_s"] = 60
        cut["executions"] = [dict(unit_id="0", order_id="work", operation_id="cut", state="running",
                                  actual_starts_at=STAMP, resource_id="mill")]
        raw = simulate_track(cut, [], {})
        self.assertEqual(raw["operations"][0]["end_s"], 50)
        self.assertEqual(raw["horizon_s"], 900)
        self.assertEqual(raw, simulate_track(cut, [], {"horizon_s": 1000}))

    def test_remaining_route_preserves_matured_and_unmatured_mes_ancestor(self):
        for model in ("flow_sequence", "discrete_job_shop"):
            with self.subTest(model=model):
                cut = snapshot(1)
                cut["plant"]["planning_model"] = model
                finish = cut["processes"]["operations"][0]
                finish.update(predecessor_ids=["form"], min_lag_s=12)
                cut["processes"]["operations"].append(dict(operation_id="form", duration_s=60,
                                                           required_roles=["mill"], predecessor_ids=[]))
                prior = dict(order_id="work", unit_id="0", operation_id="form", resource_id="mill")
                cut["executions"] = [dict(prior, state="completed", actual_starts_at="2026-03-04T09:59:00+00:00",
                                          actual_ends_at=STAMP)]
                alloc = dict(order_id="work", unit_id="0", operation_id="form", resource_ids=["mill"], start_s=100)
                cut["schedules"] = [alloc]
                rows = {r["operation_id"]: r for r in simulate_track(cut, [alloc], {})["operations"]}
                self.assertEqual((rows["form"]["start_s"], rows["form"]["end_s"], rows["form"]["locked"]),
                                 (-60, 0, True))
                self.assertEqual(rows["cut"]["start_s"], 12)
                cut["executions"].clear()
                self.assertEqual([r["operation_id"] for r in simulate_track(cut, [alloc], {})["operations"]], ["cut"])

    def test_transitive_unitless_mes_ancestor_and_scoped_allocation(self):
        cut = snapshot()
        cut["processes"]["operations"][0].update(predecessor_ids=["intermediate"], min_lag_s=5)
        cut["processes"]["operations"].extend([
            dict(operation_id="intermediate", duration_s=4, required_roles=["mill"], predecessor_ids=["first"]),
            dict(operation_id="first", duration_s=8, required_roles=["mill"], predecessor_ids=[])])
        cut["units"][1]["route"] = ["first"]
        cut["executions"] = [dict(order_id="work", operation_id="first", state="completed",
                                  completed_quantity=1, resource_id="mill",
                                  actual_starts_at="2026-03-04T09:59:52+00:00", actual_ends_at=STAMP)]
        alloc = dict(order_id="work", operation_id="first", quantity=1, resource_ids=["mill"], start_s=30)
        rows = {(r["unit_id"], r["operation_id"]): r for r in simulate_track(cut, [alloc], {})["operations"]}
        self.assertEqual(rows["0", "first"]["end_s"], 0)
        self.assertEqual(rows["0", "cut"]["start_s"], 5)
        self.assertEqual(rows["1", "first"]["start_s"], 30)

    def test_sensor_freshness_uses_frozen_cut_and_measured_evidence(self):
        cut = snapshot(1)
        cut["resources"][0]["telemetry_required"] = True
        sample = dict(resource_id="mill", state="idle", metrics={}, observed_at=STAMP)
        for telemetry in ([], [dict(sample, telemetry_stale=True)], [dict(sample, metrics={"stale": True})],
                          [dict(sample, evidence_kind="inferred")],
                          [dict(sample, observed_at="2026-03-04T09:59:47+00:00")]):
            cut["telemetry"] = telemetry
            with self.subTest(telemetry=telemetry):
                self.assertIsNone(simulate_track(cut, [], {})["operations"][0]["start_s"])
        cut["telemetry"] = [dict(sample, observed_at="2026-03-04T09:59:55+00:00")]
        self.assertEqual(simulate_track(cut, [], {})["operations"][0]["start_s"], 0)
