"""Independent K3.3 micro-traces on the order-level discrete shift clock."""

from copy import deepcopy
from unittest import TestCase

from tests.fakes.discrete_fixture import cycle_cut, intake_cut, setup_cut
from tests.fakes.coverage_cases import stamp
from twin_hub.simulation.engine import simulate_track
from twin_hub.simulation.equivalence import cut_binding, verify_no_disturbance
from twin_hub.simulation.runs import RunStore


def visit(cut, index, start, duration, op="form", machines=None, **extra):
    return dict(order_id=cut["orders"][index]["order_id"], unit_id="", operation_id=op,
                operation_instance_id=op, visit_index=1, route_version="", start_s=start,
                end_s=start + duration, resource_ids=machines or ["machine-" + op], **extra)


def reference(cut, rows, moves=None):
    return dict(binding=cut_binding(cut), selected_order_ids=[o["order_id"] for o in cut["orders"]],
                operations=[dict(r, release_s=r["end_s"], locked=r.get("locked", False)) for r in rows],
                buffer_events=moves or [], material_lot_allocations=[])


def fact(cut, row, completed=True):
    actual = dict(order_id=row["order_id"], operation_id=row["operation_id"], execution_id="fact-"+row["order_id"],
                  resource_id=row["resource_ids"][0], starts_at=stamp(cut, row["start_s"]),
                  ends_at=stamp(cut, row["end_s"]), actual_starts_at=stamp(cut, row["start_s"]),
                  completed_quantity=0, state="running")
    if completed:
        actual.update(state="completed", actual_ends_at=stamp(cut, row["end_s"]), completed_quantity=1)
    cut["executions"].append(actual)
    row["locked"] = True


def buffered(cut, starts):
    return [visit(cut, i, t + delay, 10, op) for i, t in enumerate(starts)
            for op, delay in (("form", 0), ("finish", 10))]


class DiscreteTwinTests(TestCase):
    def test_chosen_duration_occupies_every_resource_and_energy_matches_group(self):
        cut = cycle_cut()
        for rid, duration, cost in (("fast-form", 12, 132), ("machine-form", 30, 60)):
            rows = [visit(cut, 0, 0, duration, machines=["operator", rid])]
            before = deepcopy((cut, rows))
            trace = simulate_track(cut, rows, {})
            self.assertEqual((cut, rows), before)
            self.assertEqual({r["resource_id"]: r["end_s"] for r in trace["intervals"] if r["state"] == "running"},
                             {"operator": duration, rid: duration})
            self.assertEqual((trace["total_cost"], trace["operations"][0]["energy_cost"]), (cost, cost))
            result = verify_no_disturbance(cut, reference(cut, rows))
            self.assertTrue(result["passed"], result)
            forged = reference(cut, rows)
            forged["operations"][0]["end_s"] -= 1
            self.assertFalse(verify_no_disturbance(cut, forged)["passed"])

    def test_cycle_mapping_and_actual_group_fail_closed(self):
        for mapping in ({"machine-form": 1}, {"fast-form": True, "machine-form": 2},
                        {"fast-form": 0, "machine-form": 3}, {"fast-form": 1, "machine-form": 2, "operator": 4}):
            cut = cycle_cut()
            cut["processes"]["operations"][0]["parameters"]["resource_cycle_s"] = mapping
            with self.assertRaises(ValueError):
                simulate_track(cut, [], {})
        cut = cycle_cut()
        with self.assertRaises(ValueError):
            simulate_track(cut, [visit(cut, 0, 0, 12, machines=["fast-form", "machine-form", "operator"])], {})

    def test_setup_is_advance_work_with_exact_transition_and_lock_history(self):
        cut = setup_cut()
        rows = [visit(cut, 0, 0, 10), visit(cut, 1, 17, 10)]
        proof = reference(cut, rows)
        proof["operations"][1].update(setup_start_s=10, setup_from="red", setup_to="blue", setup_s=7, setup_cost=3)
        result = verify_no_disturbance(cut, proof)
        self.assertTrue(result["passed"], result)
        proof["operations"][1]["setup_cost"] = 1
        self.assertFalse(verify_no_disturbance(cut, proof)["passed"])
        fact(cut, rows[0])
        cut["as_of"] = stamp(cut, 10)
        trace = simulate_track(cut, rows[1:], {})
        self.assertEqual(trace["total_cost"], 3)
        self.assertEqual([(e["kind"], e["offset_s"]) for e in trace["events"] if e["kind"] == "setup_start"],
                         [("setup_start", 0)])
        self.assertEqual(trace["operations"][1]["end_s"], 17)
        cut["resources"][0]["unavailable_windows"] = [[stamp(cut, 10), stamp(cut, 14)]]
        self.assertEqual(simulate_track(cut, rows[1:], {})["operations"][1]["end_s"], 21)

    def test_intake_counts_batch_pieces_and_simultaneous_arrivals_not_starts(self):
        cut = intake_cut(quantity=2, limit=3)
        rows = buffered(cut, [0, 0])
        trace = simulate_track(cut, rows, {})
        self.assertEqual(len(trace["operations"]), 4)
        self.assertEqual(trace["intake_peak"], {"queue": 4})
        self.assertEqual([r["rule"] for r in trace["violations"]], ["buffer_intake_window"])
        rows = buffered(cut, [0, 20])
        clear = simulate_track(cut, rows, {})
        self.assertFalse(clear["violations"])
        self.assertEqual(clear["intake_peak"], {"queue": 2})
        self.assertEqual(RunStore().create(cut, rows)["metrics"]["candidate"]["throughput_units"], 4)

    def test_intake_projection_contains_transfer_order_and_aggregate_operation(self):
        cut = intake_cut()
        rows = buffered(cut, [0, 20])
        moves = []
        for index, at in enumerate((10, 30)):
            unit = cut["units"][index]
            for kind, op, level in (("buffer_enter", "form", 1), ("buffer_exit", "finish", 0)):
                moves.append(dict(order_id=unit["order_id"], operation_instance_id=op, unit_id=unit["unit_id"],
                                  buffer_id="queue", kind=kind, at_s=at, quantity_after=level,
                                  position_index=0, lane_id="L1"))
        proof = reference(cut, rows, moves)
        result = verify_no_disturbance(cut, proof)
        self.assertTrue(result["passed"], result)
        proof["buffer_events"][0]["at_s"] -= 1
        self.assertFalse(verify_no_disturbance(cut, proof)["passed"])

    def test_no_ambiguous_units_setups_or_quantity(self):
        for change in ("initial", "transition", "parallel", "count", "window"):
            cut = setup_cut() if change in ("initial", "transition", "parallel") else intake_cut()
            if change == "initial":
                cut["resources"][0].pop("initial_setup")
            elif change == "transition":
                del cut["processes"]["sequence_setup"]["form"]["red"]["blue"]
            elif change == "parallel":
                cut["resources"][0]["capacity"] = 2
            elif change == "window":
                del cut["buffers"][0]["intake_window_s"]
            else:
                cut["orders"][0]["quantity"] = 2
            with self.subTest(change=change), self.assertRaises(ValueError):
                simulate_track(cut, [], {})

    def test_cp_cycle_and_sequence_costs_on_actual_and_pending_rows(self):
        from tests.fakes.discrete_fixture import actual, candidate
        from iuos.app.what_if_api import _plan_rows

        for make in (cycle_cut, setup_cut):
            for mode in ("normal", "running", "completed"):
                cut = make(count=2)
                if mode != "normal":
                    fields = dict(rid="fast-form", resources=["fast-form", "operator"], duration=12)
                    actual(cut, end=7 if mode == "completed" else None, **(fields if make == cycle_cut else {}))
                plan = candidate(cut, second={"running": 5, "completed": 7, "normal": 0}[mode])
                self.assertTrue(plan.feasible, plan.status)
                raw = _plan_rows(plan, cut)
                trace = simulate_track(cut, raw, {})
                self.assertEqual(trace["total_cost"], plan.total_cost)
                offset = {"running": 5, "completed": 7, "normal": 0}[mode]
                keys = ("order_id", "operation_id", "operation_instance_id", "unit_id", "visit_index",
                        "route_version", "resource_ids", "start_s", "end_s")
                rows = [{k: r[k] for k in keys} for r in raw]
                for row in rows:
                    row["locked"] = mode != "normal" and row["order_id"] == cut["orders"][0]["order_id"]
                    if make == setup_cut and row["order_id"] == cut["orders"][1]["order_id"]:
                        row["setup_start_s"] = row["start_s"] - 7
                proof = reference(cut, rows)
                result = verify_no_disturbance(cut, proof)
                self.assertTrue(result["passed"], (mode, make, result))
                self.assertEqual(max(r["end_s"] for r in trace["operations"]) + offset, max(op.end_s for op in plan.operations))
                proof["operations"][0]["energy_cost"] = 999
                self.assertFalse(verify_no_disturbance(cut, proof)["passed"])

    def test_historical_arrival_is_counted_once_even_after_departure(self):
        from tests.fakes.discrete_fixture import actual

        cut = intake_cut()
        actual(cut, start=-16, end=-5)
        actual(cut, start=-5, end=-1, operation="finish", rid="machine-finish")
        first = cut["units"][0]
        event = dict(order_id=first["order_id"], operation_id="form", unit_id=first["unit_id"], event_id="one",
                     completed_quantity=1, buffer_id="queue", occurred_at=stamp(cut, -5), kind="buffer_enter")
        cut["buffer_events"] = [event]
        for start, peak in ((4, 2), (5, 1)):
            trace = simulate_track(cut, buffered(cut, [0, start])[2:], {})
            self.assertEqual(trace["intake_peak"], {"queue": peak})
        for change in (dict(event_id="again"), dict(occurred_at=stamp(cut, -4)), dict(operation_instance_id="fake")):
            cut["buffer_events"] = [event, dict(event, **change)] if "event_id" in change else [dict(event, **change)]
            with self.subTest(change=change), self.assertRaises(ValueError):
                simulate_track(cut, [], {})

    def test_intake_and_capacity_count_every_piece_during_buffer_lag(self):
        from tests.fakes.discrete_fixture import candidate
        from iuos.app.what_if_api import _plan_rows

        cut = intake_cut(limit=4, quantity=2)
        zone = cut["buffers"][0]
        zone.update(capacity=2, min_lag_s=5)
        zone["lanes"][0]["capacity"] = 2
        plan = candidate(cut)
        rows = _plan_rows(plan, cut)
        trace = simulate_track(cut, rows, {})
        self.assertEqual(max(r["end_s"] for r in trace["operations"]), plan.makespan_s)
        self.assertEqual(len([e for e in trace["events"] if e["kind"] == "buffer_enter"]), 4)
        self.assertEqual(trace["intake_peak"], {"queue": 4})
        self.assertEqual(RunStore().create(cut, rows)["metrics"]["candidate"]["buffer_peak"]["peak_occupancy"], 2)

    def test_unproven_auxiliary_or_partial_group_completion_is_rejected(self):
        from tests.fakes.discrete_fixture import actual

        cut = cycle_cut()
        actual(cut, rid="fast-form", duration=12)
        with self.assertRaises(ValueError):
            simulate_track(cut, [], {})
        cut = intake_cut(quantity=2)
        actual(cut, start=-10, end=0)["completed_quantity"] = 1
        with self.assertRaises(ValueError):
            simulate_track(cut, [], {})

    def test_total_cost_and_zero_default_change_table_are_independently_checked(self):
        cut = cycle_cut()
        cut["processes"]["sequence_setup"] = {"form": {"type": {"type": dict(duration_s=0)}}}
        rows = [visit(cut, 0, 0, 12, machines=["fast-form", "operator"])]
        proof = dict(reference(cut, rows), total_cost=132)
        result = verify_no_disturbance(cut, proof)
        self.assertTrue(result["passed"], result)
        self.assertEqual(RunStore().create(cut, rows)["metrics"]["candidate"]["total_cost"], 132)
        proof["total_cost"] = 131
        self.assertFalse(verify_no_disturbance(cut, proof)["passed"])

    def test_intake_rejects_partial_resource_projection(self):
        cut = intake_cut()
        first = cut["resources"][0]
        cut["resources"].append(dict(deepcopy(first), resource_id="alternative"))
        with self.assertRaises(ValueError):
            simulate_track(cut, [], {})

    def test_locked_cycle_requires_primary_on_mes_and_one_matching_booking(self):
        from tests.fakes.discrete_fixture import actual

        for mismatch in ("auxiliary", "duplicate", "outage", "tampered_hint"):
            cut = cycle_cut()
            actual(cut, rid="operator" if mismatch == "auxiliary" else "fast-form", end=7, duration=12,
                   resources=["fast-form", "operator"])
            cut["as_of"] = stamp(cut, 7)
            rows = []
            if mismatch == "duplicate":
                cut["schedules"].append(dict(cut["schedules"][0], allocation_id="second"))
            elif mismatch == "outage":
                cut["resources"][1]["unavailable_windows"] = [[stamp(cut, 3), stamp(cut, 6)]]
            elif mismatch == "tampered_hint":
                rows = [visit(cut, 0, 0, 7, machines=["machine-form", "operator"])]
            with self.subTest(mismatch=mismatch), self.assertRaises(ValueError):
                simulate_track(cut, rows, {})

    def test_rolling_cost_includes_completed_last_family_without_elapsed_setup(self):
        from tests.fakes.discrete_fixture import actual

        cut = setup_cut()
        actual(cut, index=1, start=-12, end=-4)
        rows = [visit(cut, 0, 11, 10), visit(cut, 1, -12, 8, locked=True)]
        trace = simulate_track(cut, rows, {})
        self.assertEqual(trace["total_cost"], 8)
        self.assertEqual([e["offset_s"] for e in trace["events"] if e["kind"] == "setup_start"], [0])
        rows[0].update(setup_start_s=0)
        result = verify_no_disturbance(cut, dict(reference(cut, rows), total_cost=8))
        self.assertTrue(result["passed"], result)
