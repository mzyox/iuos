"""Physical counterexamples, fair CP-SAT comparison and a measured dual-track shift."""

from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import platform
from time import perf_counter
from unittest import TestCase

from iuos.adapters.southbound_graph import graph_from_cut
from iuos.domain import canonical_json
from iuos.engine import plan_schedule
from tests.fakes.automotive_emitter.model import AutomotiveEmitter, CASES, example
from tests.fakes.twin_planning import view_for
from twin_hub.simulation import RunStore


KEYS = {"makespan_s", "throughput_units", "tardiness_s", "utilization", "blocking_time_s",
        "starvation_time_s", "setup_time_s", "buffer_peak", "material_shortage", "wip"}
ROOT = Path(__file__).resolve().parents[2]


def stamp(view, seconds):
    return (datetime.fromisoformat(view["as_of"]) + timedelta(seconds=seconds)).isoformat()


def allocation(view, unit, op, resource, start):
    order = next(row["order_id"] for row in view["units"] if row["unit_id"] == unit)
    return dict(allocation_id=unit + "/" + op, order_id=order, unit_id=unit, operation_id=op,
                resource_ids=[resource], quantity=1, starts_at=stamp(view, start), ends_at=stamp(view, start + 1))


def buffered_pair():
    view = view_for("flow_sequence")
    first = view["units"][0]
    waiting = dict(deepcopy(first), unit_id="opening", route=["finish"],
                   current_position=dict(kind="buffer", ref_id="queue", lane_id="L1", position_index=0))
    view["units"].append(waiting)
    view["orders"][0]["quantity"] = 2
    view["resources"][0]["capacity"] = view["resources"][1]["capacity"] = 1
    buf = view["buffers"][0]
    buf.update(capacity=1, initial_occupancy=1, occupants=["opening"], min_lag_s=120, kind="soak_rack")
    buf["lanes"][0].update(capacity=1, units=[dict(unit_id="opening", position_index=0, entered_at=view["as_of"])])
    view["schedules"] = [allocation(view, first["unit_id"], "form", "machine-form", 0),
                         allocation(view, "opening", "finish", "machine-finish", 300),
                         allocation(view, first["unit_id"], "finish", "machine-finish", 61)]
    return view


def station(frame, key):
    return next(row for row in frame["stations"] if row["resource_id"] == key)


def operation(detail, track, uid, op):
    return next(row for row in detail["tracks"][track]["operations"]
                if row["unit_id"] == uid and row["operation_id"] == op)


class SimulationContract(TestCase):
    def setUp(self):
        self.store = RunStore()

    def test_each_playback_track_retains_the_frozen_station_layout(self):
        view = buffered_pair()
        layout = dict(stage_order=1, lane_index=2, zone="forming", downstream_ids=["machine-finish"])
        view["resources"][0]["layout"] = deepcopy(layout)
        run = self.store.create(view, [])
        view["resources"][0]["layout"]["downstream_ids"].clear()
        frame = self.store.frame(run["run_id"], offset_s=0)
        for track in ("baseline", "candidate"):
            row = station(frame[track], view["resources"][0]["resource_id"])
            self.assertEqual(row.get("layout"), layout)

    def test_full_buffer_holds_station_until_pull_then_starts_new_soak(self):
        view = buffered_pair()
        frozen = deepcopy(view)
        run = self.store.create(view, view["schedules"])
        self.assertEqual(view, frozen)
        metrics = run["metrics"]
        for name in ("baseline", "candidate", "delta"):
            self.assertEqual(set(metrics[name]), KEYS)
        self.assertEqual(metrics["candidate"]["blocking_time_s"], 240)
        self.assertEqual(metrics["candidate"]["buffer_peak"]["peak_occupancy"], 1)
        self.assertEqual(metrics["candidate"]["throughput_units"], 2)
        self.assertEqual(metrics["delta"]["makespan_s"], 0)
        self.assertEqual(operation(run, "candidate", "VIN-02", "finish")["start_s"], 420)
        blocked = self.store.frame(run["run_id"], offset_s=299)
        self.assertEqual(blocked, self.store.frame(run["run_id"], at=stamp(view, 299)))
        self.assertEqual(station(blocked["candidate"], "machine-form")["state"], "blocked")
        self.assertEqual(blocked["candidate"]["metrics"]["blocking_time_s"], 239)
        self.assertEqual(blocked["candidate"]["buffers"][0]["occupants"], ["opening"])
        soak = self.store.frame(run["run_id"], offset_s=390)["candidate"]
        self.assertEqual(soak["buffers"][0]["occupants"], ["VIN-02"])
        self.assertEqual(station(soak, "machine-finish")["reason"], "soak_wait")
        self.assertNotIn('"confirmed"', json.dumps(blocked))

    def test_late_stock_shifts_physical_start_on_both_tracks(self):
        view = view_for("discrete_job_shop")
        view["materials"] = example("assembly")["materials"]
        view["materials"]["requirements"][0].update(order_id="ORDER-A", operation_id="form")
        supply = view["materials"]["supplies"][0]
        supply.update(available_at=stamp(view, 300), available_s=300)
        run = self.store.create(view, [])
        for track in ("baseline", "candidate"):
            self.assertEqual(operation(run, track, "VIN-02", "form")["start_s"], 300)
            shortage = run["metrics"][track]["material_shortage"]
            self.assertEqual(shortage["shortage_wait_s"], 300)
            self.assertEqual(shortage["unmet_count"], 0)
        self.assertEqual(self.store.frame(run["run_id"], offset_s=200)["candidate"]["metrics"]
                         ["material_shortage"]["shortage_wait_s"], 200)

    def test_parallel_children_converge_after_late_child_and_soak(self):
        view = example("assembly")
        view["processes"]["operations"][-1]["min_lag_s"] = 10
        view["buffers"][0]["min_lag_s"] = 120
        view["schedules"] = [allocation(view, "chassis-01", "chassis", "C1", 300)]
        run = self.store.create(view, view["schedules"])
        self.assertEqual(operation(run, "baseline", "potting-01", "potting")["end_s"], 75)
        self.assertEqual(operation(run, "candidate", "chassis-01", "chassis")["end_s"], 400)
        self.assertGreaterEqual(operation(run, "candidate", "PACK-01", "join")["start_s"], 410)
        self.assertEqual(run["metrics"]["candidate"]["throughput_units"], 1)
        self.assertGreater(run["tracks"]["candidate"]["starvation_by_reason"]["marriage_wait"], 0)

    def test_horizon_shortage_and_later_receipt_are_distinct_in_playback(self):
        view = view_for("discrete_job_shop")
        view["materials"] = example("assembly")["materials"]
        view["materials"]["requirements"][0].update(order_id="ORDER-A", operation_id="form")
        run = self.store.create(view, [], dict(horizon_s=200, material_delays={"opening-resin": 300}))
        before = self.store.frame(run["run_id"], offset_s=199)["candidate"]
        after = self.store.frame(run["run_id"], offset_s=301)["candidate"]
        self.assertEqual(before["material_shortages"][0]["shortage_quantity"], 1)
        self.assertEqual(after["material_shortages"], [])
        self.assertEqual(after["metrics"]["material_shortage"]["unmet_count"], 1)
        self.assertEqual(after["metrics"]["throughput_units"], 0)
        self.assertEqual(after["current_wip"], 1)

    def test_scrapped_opening_unit_keeps_slot_and_all_forecast_evidence_is_simulated(self):
        view = buffered_pair()
        waiting = view["units"][-1]
        waiting.update(status="scrapped")
        waiting["current_position"]["evidence_kind"] = "confirmed"
        buf = view["buffers"][0]
        buf["position_basis"] = buf["lanes"][0]["units"][0]["evidence_kind"] = "confirmed"
        run = self.store.create(view, view["schedules"], {"horizon_s": 70})
        frame = self.store.frame(run["run_id"], offset_s=70)["baseline"]
        self.assertEqual(frame["current_wip"], 1)
        self.assertEqual(frame["buffers"][0]["occupants"], ["opening"])
        self.assertEqual(station(frame, "machine-form")["state"], "blocked")
        self.assertNotIn('"confirmed"', json.dumps(frame))

    def test_per_resource_utilization_wip_and_weighted_tardiness_have_exact_units(self):
        view = view_for("discrete_job_shop")
        for resource in view["resources"]:
            resource["capacity"] = 1
        view["buffers"][0]["min_lag_s"] = 0
        view["orders"][0].update(due_s=100, due_at=stamp(view, 100), tardiness_weight=3)
        run = self.store.create(view, [], {"horizon_s": 240})
        metrics, track = run["metrics"]["candidate"], run["tracks"]["candidate"]
        self.assertEqual(metrics["wip"], {"average_units": 0.5, "peak_units": 1})
        self.assertEqual(metrics["utilization"], 0.25)
        self.assertEqual(metrics["tardiness_s"], 20)
        self.assertEqual(track["weighted_tardiness_s"], 60)
        self.assertEqual(track["stations"]["machine-form"]["running_s"], 60)
        self.assertEqual(track["incomplete_operations"], 0)

    def test_midshift_utilization_includes_only_locked_work_in_elapsed_shift(self):
        view = view_for("discrete_job_shop")
        view["as_of"] = view["captured_at"] = stamp(view, 90)
        for resource in view["resources"]:
            resource.update(capacity=1, telemetry_required=False)
        view["telemetry"] = []
        view["buffers"][0]["min_lag_s"] = 0
        view["executions"] = [dict(execution_id="actual", state="completed", completed_quantity=1,
                                   unit_id="VIN-02", order_id="ORDER-A", operation_id="form",
                                   resource_id="machine-form", actual_starts_at=stamp(view, -90),
                                   actual_ends_at=stamp(view, -30))]
        run = self.store.create(view, [], {"horizon_s": 240})
        at_cut = self.store.frame(run["run_id"], offset_s=0)["baseline"]
        self.assertAlmostEqual(at_cut["metrics"]["utilization"], 60 / 180)
        self.assertAlmostEqual(run["metrics"]["candidate"]["utilization"], 120 / 480)
        self.assertEqual(run["timeline"]["forecast_horizon_s"], 150)

    def test_actual_kernel_candidate_against_late_aps_allocations(self):
        for model in ("discrete_job_shop", "flow_sequence"):
            with self.subTest(model=model):
                view = view_for(model)
                view["snapshot_id"] = "late-aps-" + model
                view["telemetry"] = []
                view["orders"][0].update(due_s=300, due_at=stamp(view, 300))
                for rid in view["resources"]:
                    rid.update(telemetry_required=False, capacity=1)
                view["schedules"] = [allocation(view, "VIN-02", op, "machine-" + op, t)
                                     for op, t in (("form", 500), ("finish", 700))]
                graph = graph_from_cut(view, 78, 10)
                plan = plan_schedule(graph, as_of=view["as_of"], approval_lead_seconds=0, allow_tardiness=True)
                self.assertTrue(plan.feasible, plan.status)
                self.assertEqual(plan.snapshot_id, view["snapshot_id"])
                rows = json.loads(canonical_json(plan.operations))
                if model == "flow_sequence":
                    for row in rows:
                        row["operation_id"], row["unit_id"] = row["operation_id"].split("/", 1)
                run = self.store.create(view, rows, plan_id=plan.plan_id)
                self.assertLess(run["metrics"]["delta"]["makespan_s"], -300)
                self.assertLess(run["metrics"]["delta"]["tardiness_s"], -300)
                self.assertEqual(run["metrics"]["candidate"]["throughput_units"], 1)

    def test_emitter_scenarios_have_deterministic_physical_outcomes(self):
        for case in CASES:
            with self.subTest(case=case):
                view = AutomotiveEmitter(seed=27, scenario=case).state
                run = self.store.create(view, [])
                a, b = (run["metrics"][name] for name in ("baseline", "candidate"))
                self.assertEqual(a, b)
                self.assertEqual(set(a), KEYS)
                expected = {"rush_order": 3, "machine_outage": 0, "marriage_shortage": 0}.get(case, 2)
                self.assertEqual(b["throughput_units"], expected)
                if case == "marriage_shortage":
                    # The missing kit strands the head of the final FIFO. Feed the complete kit first.
                    row = allocation(view, "VIN-01", "paint", "P1", 350)
                    repair = self.store.create(view, [row])
                    self.assertEqual(repair["metrics"]["delta"]["throughput_units"], 1)
                    self.assertIsNone(operation(repair, "candidate", "VIN-01", "assembly")["start_s"])
                if case == "material_delay":
                    self.assertGreater(b["material_shortage"]["shortage_wait_s"], 3000)
                if case == "buffer_full":
                    self.assertEqual(b["buffer_peak"]["peak_utilization"], 1)

    def test_dual_track_single_shift_benchmark(self):
        view = AutomotiveEmitter(seed=91, units=32).state
        view["plant"]["horizon_s"] = 8 * 3600
        operations = sum(len(unit["route"]) for unit in view["units"])
        self.assertGreater(operations, 100)
        started = perf_counter()
        run = self.store.create(view, [])
        elapsed = perf_counter() - started
        self.assertEqual(run["metrics"]["candidate"]["throughput_units"], 32)
        report = dict(elapsed_s=elapsed, limit_s=5.0, tracks=2, snapshot_id=run["snapshot_id"],
                      horizon_s=view["plant"]["horizon_s"], primary_units=32, operations=operations,
                      python=platform.python_version(), platform=platform.platform())
        path = ROOT / ".tmp/t3/what_if_benchmark.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        self.assertLess(elapsed, 5.0, report)
