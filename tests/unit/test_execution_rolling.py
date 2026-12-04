"""Historical dispatch assignments constrain both shift and job-shop planning."""

from dataclasses import replace
from datetime import datetime, timedelta
import json
from pathlib import Path
from unittest import TestCase

from iuos.domain import ExecutionRecord, ScheduleAllocation, SemanticGraph
from iuos.engine import solve_schedule, sync_semantic_graph, verify_plan
from iuos.engine.flow_dispatch import existing_line_windows, scheduled_flow_operations, shift_anchor
from iuos.engine.graph_sync import process_drift
from iuos.engine.saga import _change_records
from iuos.engine.solver import solve_flow_schedule
from iuos.engine._flow_rules import verify_flow_rules
from iuos.adapters.shift_graph import shift_graph
from tests.fakes.industrial import build_fake_bundle


class RollingExecutionTests(TestCase):
    def test_external_mes_actuals_reserve_shift_line_without_exposing_orders_in_the_shift(self):
        from iuos.domain import CandidatePlan
        from iuos.engine.flow_dispatch import shift_reservations
        from iuos.engine.verifier import verify_flow_plan

        source = Path(__file__).resolve().parents[2] / "deploy/scenarios/automotive_shift.json"
        scene = json.loads(source.read_text(encoding="utf-8"))
        scene["vehicles"] = [scene["vehicles"][0]]
        scene["orders"] = [{**scene["orders"][0], "quantity": 1}]
        origin = shift_anchor(scene)
        end = (origin + timedelta(seconds=301)).isoformat()
        job = ExecutionRecord("outside", "previous-order", "assemble", "completed", 1, "A", "v1",
                              actual_starts_at=origin.isoformat(), actual_ends_at=end)
        graph = shift_graph(scene, build_fake_bundle(executions=(job,)))
        self.assertEqual(graph.executions, {})
        self.assertEqual(graph.shared_executions, (job,))
        planned = {(scene["orders"][0]["id"], "A/" + scene["vehicles"][0]["id"])}
        windows = tuple(shift_reservations(graph, planned, origin))
        self.assertEqual(windows, (("A", 0, 301),))
        for occupied in ((), windows):
            raw = solve_flow_schedule(scene, reservations=occupied)
            self.assertIn(raw["status"], ("OPTIMAL", "FEASIBLE"))
            ops = scheduled_flow_operations(scene, raw)
            plan = CandidatePlan("p", graph.plant_namespace, ops, graph.version_tokens, "changeover",
                                 makespan_min=(raw["makespan_s"] + 59) // 60, plant_timezone=scene["timezone"],
                                 shift_start=scene["shift_start"], wall_clock_bound=False)
            proof, _ = verify_flow_plan(plan, scene, graph, raw)
            self.assertEqual(proof.verified, bool(occupied))
            self.assertEqual(ops[0].starts_at >= end, bool(occupied))

    def test_job_shop_keeps_exact_as_built_window_after_clock_and_process_advance(self):
        shift = datetime.fromisoformat("2026-12-01T08:00:00+00:00")
        begin, finish = [shift + timedelta(seconds=s) for s in (17, 1079)]
        record = ExecutionRecord("mes-cut", "ORD-A", "cut", "completed", 1, "M1", "old",
                                 actual_starts_at=begin.isoformat(), actual_ends_at=finish.isoformat())
        aps = ScheduleAllocation("aps-cut", "ORD-A", "cut", ("M1",), shift.isoformat(),
                                 (shift + timedelta(minutes=20)).isoformat(), 0, 20)
        ports = build_fake_bundle(allocations=(aps,), executions=(record,))
        graph = replace(sync_semantic_graph("plant", ports), synced_at=(shift + timedelta(minutes=25)).isoformat())
        plan = solve_schedule(graph, ["ORD-A"])
        self.assertTrue(plan.feasible)
        cut, inspect = plan.operations
        self.assertEqual((cut.starts_at, cut.ends_at, cut.resource_ids), (begin.isoformat(), finish.isoformat(), ("M1",)))
        self.assertGreaterEqual(inspect.start_min, 25)
        self.assertTrue(verify_plan(plan, graph).verified)
        forged = replace(plan, operations=(replace(cut, starts_at=shift.isoformat()), inspect))
        self.assertFalse(verify_plan(forged, graph).verified)
        allocations, executions = _change_records(plan, graph)
        self.assertIn(record, executions)
        self.assertIn(aps, allocations)
        self.assertEqual(process_drift(graph), [])

    def test_shift_prefers_actual_duration_and_free_operations_follow_progress(self):
        source = Path(__file__).resolve().parents[2] / "deploy/scenarios/automotive_shift.json"
        scene = json.loads(source.read_text(encoding="utf-8"))
        scene["vehicles"] = [scene["vehicles"][0], scene["vehicles"][2]]
        scene["vehicles"][0]["options"] = ["battery"]
        scene["orders"] = [{**scene["orders"][0], "quantity": 2}]
        scene["materials"]["supplies"][0]["quantity"] = 1
        anchor = shift_anchor(scene)
        instant = lambda s: (anchor + timedelta(seconds=s)).isoformat()
        locked = ExecutionRecord("first", "SO-01", "A/V01", "completed", 1, "A", "as-built",
                                 instant(0), instant(150), "V01", actual_starts_at=instant(11),
                                 actual_ends_at=instant(185))
        raw = solve_flow_schedule(scene, executions=[locked], as_of=instant(230))
        self.assertIn(raw["status"], ("FEASIBLE", "OPTIMAL"))
        report = verify_flow_rules(scene, raw, executions=[locked])
        self.assertTrue(report["ok"])
        self.assertEqual(report["materials"]["PACK-STD"]["total_consumed"], 2)
        first, other = scheduled_flow_operations(scene, raw)
        self.assertEqual((first.unit_id, first.starts_at, first.ends_at), ("V01", instant(11), instant(185)))
        self.assertGreaterEqual(other.starts_at, instant(600))
        altered = replace(locked, actual_ends_at=instant(170))
        self.assertFalse(verify_flow_rules(scene, raw, executions=[altered])["ok"])

    def test_rolling_cutoff_actual_issues_and_overdue_line_release(self):
        scene = json.loads((Path(__file__).resolve().parents[2] / "deploy/scenarios/automotive_shift.json")
                           .read_text(encoding="utf-8"))
        scene["orders"] = [{**scene["orders"][0], "quantity": 3}]
        scene["vehicles"] = [{**v, "initial": "painted", "options": ["battery"]} for v in scene["vehicles"][:3]]
        scene["buffers"]["PA"]["capacity"] = 3
        scene["materials"]["supplies"][1].update(available_at="08:11:00", available_s=660, quantity=1)
        instant = lambda s: (shift_anchor(scene) + timedelta(seconds=s)).isoformat()
        first, second, third = scene["vehicles"]
        def record(car, state, begin, finish=""):
            return ExecutionRecord(car["id"], car["order"], f"A/{car['id']}", state, int(state == "completed"),
                                   "A", "original-spec", instant(0), instant(150), car["id"], instant(begin), finish)
        completed = record(first, "completed", 15, instant(170))
        running = record(second, "running", 220)
        rows = completed, running
        with self.assertRaisesRegex(ValueError, "as_of"):
            solve_flow_schedule(scene, executions=rows)
        with self.assertRaisesRegex(ValueError, "as_of"):
            solve_flow_schedule(scene, executions=rows, as_of=instant(210))
        for actual in (replace(completed, actual_ends_at=""), replace(running, actual_starts_at="")):
            with self.assertRaises(ValueError):
                solve_flow_schedule(scene, executions=[actual], as_of=instant(600))
        raw = solve_flow_schedule(scene, executions=rows, as_of=instant(600))
        self.assertIn(raw["status"], ("FEASIBLE", "OPTIMAL"))
        self.assertEqual(raw["as_of"], instant(600))
        done, active, pending = raw["stages"]["A"]
        self.assertEqual((done["start_s"], done["end_s"], active["start_s"], active["end_s"]), (15, 170, 220, 750))
        self.assertGreaterEqual(pending["start_s"], 750 + pending["setup_s"])
        report = verify_flow_rules(scene, raw, executions=rows)
        self.assertTrue(report["ok"], report["violations"])
        ledger = report["materials"]["PACK-STD"]
        self.assertEqual((ledger["opening_balance"], ledger["historical_issued"], ledger["available_for_pending"],
                          ledger["expected_arrivals"], ledger["pending_demand"], ledger["closing_balance"]),
                         (2, 2, 0, 1, 1, 0))
        self.assertEqual([(e["id"], e["time_s"], e["execution_state"]) for e in ledger["events"]
                          if e["kind"] == "consumption"], [
                              (first["id"], 15, "completed"), (second["id"], 220, "running"),
                              (third["id"], pending["start_s"], "scheduled")])
        active["end_s"] = 370
        pending["start_s"] = 580
        self.assertFalse(verify_flow_rules(scene, raw, executions=rows)["ok"])

    def test_as_of_also_constrains_idle_lines_and_is_checked_against_the_raw_timeline(self):
        scene = json.loads((Path(__file__).resolve().parents[2] / "deploy/scenarios/automotive_shift.json")
                           .read_text(encoding="utf-8"))
        scene["orders"] = [{**scene["orders"][0], "quantity": 1}]
        scene["vehicles"] = [scene["vehicles"][0]]
        cutoff = shift_anchor(scene) + timedelta(seconds=811)
        for invalid in (cutoff.replace(tzinfo=None), cutoff.replace(microsecond=1)):
            with self.assertRaises(ValueError):
                solve_flow_schedule(scene, as_of=invalid.isoformat())
        raw = solve_flow_schedule(scene, as_of=cutoff.isoformat())
        self.assertEqual(raw["stages"]["A"][0]["start_s"], 811)
        self.assertTrue(verify_flow_rules(scene, raw)["ok"])
        forged = {**raw, "as_of": (cutoff + timedelta(seconds=1)).isoformat()}
        report = verify_flow_rules(scene, forged)
        self.assertFalse(report["ok"])
        self.assertTrue(any("starts before" in error for error in report["violations"]))

    def test_adjacent_reported_jobs_share_a_minute_without_overlapping(self):
        shift = datetime.fromisoformat("2026-12-01T08:00:00+00:00")
        instant = lambda s: (shift + timedelta(seconds=s)).isoformat()
        first = ExecutionRecord("job-A", "ORD-A", "cut", "completed", 1, "M1", "old",
                                actual_starts_at=instant(11), actual_ends_at=instant(267))
        second = ExecutionRecord("job-B", "ORD-B", "cut", "running", 0, "M1", "old",
                                 starts_at=instant(300), ends_at=instant(953), actual_starts_at=instant(267))
        graph = replace(sync_semantic_graph("plant", build_fake_bundle(executions=(first, second))),
                        synced_at=instant(600))
        plan = solve_schedule(graph)
        self.assertTrue(plan.feasible)
        self.assertTrue(verify_plan(plan, graph).verified)
        self.assertEqual(process_drift(graph), [])
        _, records = _change_records(plan, graph)
        self.assertTrue(first in records and second in records)
        overlapping = replace(graph, executions={first.execution_id: first,
                              second.execution_id: replace(second, actual_starts_at=instant(266))})
        self.assertFalse(solve_schedule(overlapping).feasible)

    def test_replaced_unstarted_step_does_not_block_an_order_while_external_booking_remains(self):
        from iuos.domain import CandidatePlan, ScheduledOperation

        anchor = datetime.fromisoformat("2026-12-01T08:00:00+00:00")
        start, end = anchor.isoformat(), (anchor + timedelta(minutes=5)).isoformat()
        operation = ScheduledOperation("O", "new", ("line",), start, end)
        plan = CandidatePlan("p", "plant", (operation,), {}, "makespan")
        stale = ScheduleAllocation("obsolete", "O", "old", ("line",), start, end)
        other = replace(stale, allocation_id="outside", order_id="another", resource_ids=("external",))
        sched = ExecutionRecord("scheduled", "O", "old", "scheduled")
        graph = SemanticGraph("plant", schedules={"obsolete": stale, "outside": other}, executions={"scheduled": sched})
        self.assertEqual(list(existing_line_windows(plan, graph, anchor)), [("external", 0, 300)])

    def test_generic_replan_releases_a_removed_unstarted_operation(self):
        anchor = datetime.fromisoformat("2026-12-01T08:00:00+00:00")
        stale = ScheduleAllocation("old", "ORD-A", "removed", ("M1",), anchor.isoformat(),
                                   (anchor + timedelta(hours=5)).isoformat())
        mes = ExecutionRecord("old-mes", "ORD-A", "removed", "scheduled")
        ports = build_fake_bundle(allocations=(stale,), executions=(mes,))
        graph = replace(sync_semantic_graph("plant", ports), synced_at=anchor.isoformat())
        plan = solve_schedule(graph, ["ORD-A"])
        self.assertTrue(plan.feasible)
        self.assertTrue(verify_plan(plan, graph).verified)
