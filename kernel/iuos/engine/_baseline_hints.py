"""Map eligible baseline visits into existing CP time, assignment, and ordering variables."""

from collections import defaultdict

from iuos.domain.flow_instances import flow_task_index
from iuos.domain.unit_isolation import held_slots
from ._cp_freeze import job_assignments
from ._execution_windows import shift_anchor, shift_second
from ._rolling_search import SearchFrame
from ._schedule_time import interval_window


def _job_windows(schedule):
    windows = defaultdict(list)
    for rid, resource in schedule.graph.resources.items():
        for window in resource.unavailable_windows:
            try:
                a, b = interval_window(*window, schedule.shift, schedule.plan.plant_timezone)
                if a > b:
                    raise ValueError("reversed window")
            except (OverflowError, TypeError, ValueError):
                a, b = schedule.earliest, schedule.plan.horizon_s
            windows[rid].append((a, b))
    return windows


def job_frame(schedule, search):
    if search is None:
        return None
    held = held_slots(schedule.graph, "station")
    windows = _job_windows(schedule) if search.use_warm_start else {}
    def valid(key, anchor):
        task = schedule.tasks[key]
        if task.locked:
            return task.start == anchor.start_s and set(task.locked.resource_ids) == set(anchor.resource_ids)
        if anchor.start_s < schedule.earliest or anchor.start_s + task.spec.processing_s > schedule.plan.horizon_s:
            return False
        for rid in anchor.resource_ids:
            r = schedule.graph.resources[rid]
            if len(held.get(rid, ())) >= r.capacity:
                return False
            if any(a < anchor.end_s and anchor.start_s < b for a, b in windows.get(rid, ())):
                return False
        return True
    return SearchFrame(search, schedule.model, job_assignments(schedule, schedule.tasks.keys()), valid)


def flow_frame(model, data, scene, reservations, as_of, search):
    if search is None:
        return None
    blocked = defaultdict(list)
    for rid, start, end in reservations:
        blocked[rid].append((start, end))
    cut = max(0, shift_second(as_of, shift_anchor(scene))) if as_of else 0
    def valid(key, anchor):
        if lock := data.locks.get(key):
            return lock.start == anchor.start_s and anchor.resource_ids == (lock.line,)
        if not cut <= anchor.start_s < scene["horizon_s"] or len(anchor.resource_ids) != 1:
            return False
        rid, = anchor.resource_ids
        if len(scene.get("isolated_stations", {}).get(rid, ())) >= scene["lines"][rid].get("capacity", 1):
            return False
        return all(a is not None and b is not None and (a >= anchor.end_s or b <= anchor.start_s)
                   for a, b in blocked[rid])
    frame = SearchFrame(search, model, data.assignments(scene, data.times.keys()), valid)
    if frame.valid:
        _flow_order(frame, data)
    return frame


def _flow_order(frame, data):
    members = defaultdict(list)
    known = defaultdict(set)
    visits = flow_task_index(data.units.values())
    for key in sorted(frame.valid):
        anchor = frame.options.baseline[key]
        rid, = anchor.resource_ids
        known[visits[key][0]].add(visits[key][1])
        members[rid].append((anchor.start_s, key, visits[key][1]))
    for rid, rows in members.items():
        order = [uid for _, _, uid in sorted(rows)]
        if rid in data.ordered:
            ids, slots, _ = data.ordered[rid]
            if set(order) == set(ids):
                for slot, uid in zip(slots, order):
                    frame.hint(slot, ids.index(uid), "sequence")
        elif rid in data.parallel:
            choices, arcs, _ = data.parallel[rid]
            stage = visits[rows[0][1]][0]
            if choices.keys() - known[stage]:
                continue
            for edge in zip([None, *order], [*order, None]):
                if edge in arcs:
                    frame.hint(arcs[edge], 1, "sequence")
