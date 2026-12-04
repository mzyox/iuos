"""Freeze-window agreement on bounded plant cuts and independent integer-time enumeration."""

from dataclasses import replace
from unittest import TestCase

from iuos.engine import plan_schedule, verify_plan
from tests.fakes.coverage_cases import FLOW, JOB, checked_graph, cut, parallel, stamp
from tests.helpers.exhaustive_oracle import Problem, Slot, Station, Task, Transfer, Unit, feasible, solve
from tests.helpers.rework_cases import rework_view


FORM, FINISH, BACKUP = "machine-form", "machine-finish", "parallel-form"
ORDER, RUSH = "ORDER-A", "rush"
UP, DOWN = f"{ORDER}/form", f"{ORDER}/finish"


def cell(model, *, rush=False, form_duration=1):
    view = cut(model, 2 if rush else 1)
    view["plant"]["horizon_s"] = 8
    form, finish = view["processes"]["operations"]
    form["duration_s"], finish["duration_s"] = form_duration, 1
    if rush:
        original = dict(view["orders"][0], quantity=1)
        view["orders"] = [original, dict(original, order_id=RUSH, due_s=3, due_at=stamp(view, 3))]
        view["units"][1]["order_id"] = RUSH
        for prefix in ("order", "schedule", "execution"):
            view["revisions"][f"{prefix}:{RUSH}"] = view["revisions"][f"{prefix}:{ORDER}"]
    return view


def schedule(graph, **options):
    return plan_schedule(graph, objective="makespan", approval_lead_seconds=0, **options)


def close(view, index, left, right):
    view["resources"][index]["unavailable_windows"] = [[stamp(view, left), stamp(view, right)]]


def slots(plan):
    return {op.order_id + "/" + op.operation_id.split("/")[0]: Slot(op.resource_ids[0], op.start_s, op.end_s)
            for op in plan.operations}


def aps_rows(plan):
    result = []
    for op in plan.operations:
        row = dict(allocation_id="aps/" + op.operation_instance_id, order_id=op.order_id, quantity=1,
                   operation_id=op.operation_id.split("/")[0], operation_instance_id=str(op.operation_instance_id),
                   resource_ids=list(op.resource_ids), starts_at=op.starts_at, ends_at=op.ends_at)
        if op.unit_id:
            row["unit_id"] = op.unit_id
        result.append(row)
    return result


def reference(baseline, *, earliest=0, freeze=0, rush=False, backup=False, outage=()):
    jobs = (ORDER, RUSH) if rush else (ORDER,)
    form_stations = (FORM, BACKUP) if backup else (FORM,)
    tasks = tuple(Task(f"{job}/{step}", job, 1, lines) for job in jobs
                  for step, lines in (("form", form_stations), ("finish", (FINISH,))))
    links = tuple(Transfer(f"{job}/form", f"{job}/finish", buffer="queue") for job in jobs)
    stations = {rid: Station() for rid in (*form_stations, FINISH)}
    for rid, start, end in outage:
        stations[rid] = Station(unavailable=((start, end),))
    return Problem(tasks, links, stations, 8, buffers={"queue": 1}, deadlines={RUSH: 3},
                   hard_deadlines=True, baseline=baseline, earliest_s=earliest, freeze_horizon_s=freeze)


class FreezeWindowTests(TestCase):
    def triangle(self, graph, problem, *, expected, **options):
        optimum = solve(problem)
        self.assertIsNotNone(optimum)
        plan = schedule(graph, freeze_horizon_s=problem.freeze_horizon_s, **options)
        self.assertEqual(plan.status, "OPTIMAL", plan.infeasibility_explanation)
        self.assertTrue(feasible(problem, slots(plan)))
        cert = verify_plan(plan, graph, **{k: v for k, v in options.items() if k == "baseline_plan"})
        self.assertTrue(cert.verified, cert.violations)
        self.assertEqual(cert.smt_status, "UNSAT")
        self.assertEqual((optimum.frozen_violations_count, optimum.makespan), expected)
        # Both strategies project absolute shift seconds; job makespan itself is relative to as_of.
        last_finish = max(op.end_s for op in plan.operations)
        self.assertEqual((plan.frozen_violations_count, last_finish), expected)
        self.assertEqual(len(plan.frozen_violation_details), expected[0])
        return plan

    def test_rush_keeps_frozen_start_even_when_makespan_can_improve(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                old = cell(model)
                close(old, 0, 0, 3)
                baseline = schedule(checked_graph(old))
                anchors = {UP: Slot(FORM, 3, 4), DOWN: Slot(FINISH, 4, 5)}
                self.assertEqual(slots(baseline), anchors)
                new = cell(model, rush=True)
                close(new, 1, 4, 5)
                graph = checked_graph(new)
                problem = reference(anchors, earliest=1, freeze=3, rush=True, outage=((FINISH, 4, 5),))
                opts = dict(as_of=stamp(new, 1), baseline_plan=baseline)
                self.triangle(graph, replace(problem, freeze_horizon_s=0), expected=(0, 4), **opts)
                plan = self.triangle(graph, problem, expected=(0, 6), **opts)
                self.assertTrue(plan.has_baseline)
                self.assertEqual(slots(plan)[UP], anchors[UP])
                self.assertEqual(slots(plan)[DOWN], Slot(FINISH, 5, 6))

    def test_machine_outage_only_breaks_affected_aps_instance_and_count_is_audited(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = cell(model)
                baseline = schedule(checked_graph(view))
                view["schedules"] = aps_rows(baseline)
                parallel(view)
                close(view, 0, 0, 8)
                graph = checked_graph(view)
                anchors = {UP: Slot(FORM, 0, 1), DOWN: Slot(FINISH, 1, 2)}
                problem = reference(anchors, freeze=2, backup=True, outage=((FORM, 0, 8),))
                plan = self.triangle(graph, problem, expected=(1, 2))
                self.assertTrue(plan.has_baseline)
                self.assertEqual(slots(plan), {**anchors, UP: Slot(BACKUP, 0, 1)})
                detail, = plan.frozen_violation_details
                form = next(row for row in view["schedules"] if row["operation_id"] == "form")
                self.assertEqual(detail["operation_instance_id"], form["operation_instance_id"])
                self.assertEqual(tuple(detail["baseline_resource_ids"]), (FORM,))
                self.assertEqual(tuple(detail["actual_resource_ids"]), (BACKUP,))
                self.assertEqual(detail["reason"], "unavailable_window")
                for forged in (0, 2):
                    cert = verify_plan(replace(plan, frozen_violations_count=forged), graph)
                    self.assertFalse(cert.verified, (model, forged))
                    self.assertTrue(cert.violations)
                hidden = replace(plan, frozen_violations_count=0, frozen_violation_details=())
                self.assertFalse(verify_plan(hidden, graph).verified)

    def test_absent_baseline_does_not_freeze_new_work(self):
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                graph = checked_graph(cell(model))
                plan = self.triangle(graph, reference({}, freeze=8), expected=(0, 2))
                self.assertFalse(plan.has_baseline)

    def test_held_station_and_resource_states_require_the_same_minimum_reroute(self):
        for model in (JOB, FLOW):
            baseline = schedule(checked_graph(cell(model)))
            for condition in ("hold", "stopped", "degraded"):
                with self.subTest(model=model, condition=condition):
                    view = cell(model, rush=condition == "hold")
                    parallel(view)
                    problem = reference({UP: Slot(FORM, 0, 1), DOWN: Slot(FINISH, 1, 2)}, freeze=2, backup=True)
                    if condition == "hold":
                        view["units"][1].update(status="hold", current_position=dict(
                            kind="station", ref_id=FORM, lane_id=None, position_index=None))
                        blocker = Unit(view["units"][1]["unit_id"], RUSH, status="hold", station=FORM)
                        problem = replace(problem, units=(blocker,))
                    else:
                        view["resources"][0]["state"] = condition
                        problem = replace(problem, stations={**problem.stations, FORM: Station(0)})
                    plan = self.triangle(checked_graph(view), problem, expected=(1, 2), baseline_plan=baseline)
                    self.assertEqual(slots(plan)[UP], Slot(BACKUP, 0, 1))
                    detail, = plan.frozen_violation_details
                    evidence, = detail["evidence"]
                    if condition == "hold":
                        self.assertEqual(evidence["held_units"], (blocker.id,))
                    else:
                        self.assertEqual(evidence["state"], condition)

    def test_repeated_inspection_break_is_scoped_to_its_second_visit(self):
        visits = ("U-prepare-1", "U-inspect-1", "U-repair-1", "U-inspect-2", "U-trim-1")
        roles = ("prepare", "inspect", "repair", "inspect", "trim")
        tasks = tuple(Task(visit, ORDER, 2, ("line-" + role,)) for visit, role in zip(visits, roles, strict=True))
        anchors = {t.id: Slot(t.stations[0], 2*i, 2*i + 2) for i, t in enumerate(tasks)}
        stations = {t.stations[0]: Station() for t in tasks}
        stations["line-inspect"] = Station(unavailable=((6, 8),))
        problem = Problem(tasks, tuple(Transfer(a, b) for a, b in zip(visits, visits[1:])), stations, 12,
                          baseline=anchors, freeze_horizon_s=8)
        optimum = solve(problem)
        self.assertEqual((optimum.frozen_violations_count, optimum.makespan), (1, 12))
        for model in (JOB, FLOW):
            with self.subTest(model=model):
                view = rework_view(model)
                baseline = schedule(checked_graph(view))
                inspect = next(i for i, r in enumerate(view["resources"]) if r["role"] == "inspect")
                close(view, inspect, 6, 8)
                graph = checked_graph(view)
                plan = schedule(graph, freeze_horizon_s=8, baseline_plan=baseline)
                actual = {op.operation_instance_id: Slot(op.resource_ids[0], op.start_s, op.end_s)
                          for op in plan.operations}
                self.assertTrue(feasible(problem, actual))
                self.assertTrue(verify_plan(plan, graph, baseline_plan=baseline).verified)
                self.assertEqual(actual, optimum.schedule)
                self.assertEqual(plan.frozen_violations_count, optimum.frozen_violations_count)
                detail, = plan.frozen_violation_details
                self.assertEqual(detail["operation_instance_id"], "U-inspect-2")
                self.assertEqual(detail["baseline_resource_ranks"], (1,))

    def test_actual_execution_can_release_or_delay_a_frozen_visit(self):
        for model in (JOB, FLOW):
            for state in ("completed", "running"):
                with self.subTest(model=model, state=state):
                    complete = state == "completed"
                    duration = 1 if complete else 2
                    old = cell(model, form_duration=duration)
                    close(old, 0 if complete else 1, 0, 3 if complete else 4)
                    baseline = schedule(checked_graph(old))
                    anchors = {UP: Slot(FORM, 3, 4) if complete else Slot(FORM, 0, 2),
                               DOWN: Slot(FINISH, 4, 5)}
                    self.assertEqual(slots(baseline), anchors)
                    new = cell(model, form_duration=duration)
                    actual = Slot(FORM, 1, 2) if complete else Slot(FORM, 3, 5)
                    record = dict(execution_id="mes-form", order_id=ORDER, operation_id="form", state=state,
                                  resource_id=FORM, actual_starts_at=stamp(new, actual.start),
                                  starts_at=stamp(old, anchors[UP].start), ends_at=stamp(old, anchors[UP].end),
                                  completed_quantity=int(complete))
                    if complete:
                        record["actual_ends_at"] = stamp(new, actual.end)
                    if model == FLOW:
                        record["unit_id"] = new["units"][0]["unit_id"]
                    new["executions"] = [record]
                    problem = reference(anchors, earliest=3, freeze=2)
                    upstream, downstream = problem.tasks
                    problem = replace(problem, locked_visits={UP: actual}, tasks=(
                        replace(upstream, duration=duration, completed=complete), downstream))
                    expected = (0, 5) if complete else (1, 6)
                    plan = self.triangle(checked_graph(new), problem, expected=expected,
                                         baseline_plan=baseline, as_of=stamp(new, 3))
                    self.assertEqual(slots(plan)[UP], actual)
                    self.assertEqual(slots(plan)[DOWN].end, expected[1])
                    if plan.frozen_violation_details:
                        detail, = plan.frozen_violation_details
                        self.assertEqual((detail["baseline_start_s"], detail["actual_start_s"]), (4, 5))
                        self.assertEqual(detail["reason"], "upstream_actual_delay")
