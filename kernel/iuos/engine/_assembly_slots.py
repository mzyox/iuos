"""Bind assembly visits to physical line slots without changing the parent assignment."""

from collections import defaultdict
from itertools import pairwise

from iuos.domain.instances import instance_key
from iuos.domain.unit_isolation import held_slots
from ._execution_windows import shift_second
from ._schedule_time import interval_window


def _holds(schedule):
    locations = schedule.slot_model["station_slots"]
    owners = {}
    for rid, ids in held_slots(schedule.graph, "station").items():
        if rid in schedule.slot_model["resource_slots"]:
            for uid in ids:
                sid = locations[uid]
                if sid in owners and owners[sid] != uid:
                    schedule.model.add_bool_or([])
                owners[sid] = uid
    return owners


def _symmetry(model, interchangeable):
    for group in interchangeable.values():
        for first, second in pairwise(group):
            prefix = []
            for key in sorted(first):
                model.add(second[key] <= sum(prefix))
                prefix.append(first[key])


def assign_slots(schedule):
    """Only slots with identical setup, availability, and no physical evidence can be exchanged."""
    data, model = schedule.slot_model, schedule.model
    if not data:
        return {}
    holds = _holds(schedule)
    records = {instance_key(r): r for r in schedule.graph.executions.values() if r.assignment_locked()}
    by_slot = {}
    for rid, slots in data["resource_slots"].items():
        groups = defaultdict(list)
        for sid in sorted(slots):
            by_slot[sid] = {}
            if sid not in holds and not any(r.slot_id == sid for r in records.values()):
                groups[slots[sid], data["slot_windows"][sid]].append(by_slot[sid])
        for key, task in schedule.tasks.items():
            if task.locked and rid in task.locked.resource_ids:
                record = records[key]
                sid = record.slot_id
                if (task.end <= 0 or task.end > schedule.plan.horizon_s or
                        record.state == "running" and holds.get(sid, record.unit_id) != record.unit_id):
                    model.add_bool_or([])
                by_slot[sid][key] = True
            elif rid in task.choices:
                choices = []
                for sid in sorted(slots.keys() - holds.keys()):
                    selected = model.new_bool_var(f"{rid}/{sid}/{key}")
                    by_slot[sid][key] = selected
                    choices.append(selected)
                model.add(sum(choices) == task.choices[rid])
        _symmetry(model, groups)
    return by_slot


def selected_slots(schedule, solver):
    return {key: sid for sid, choices in schedule.slot_choices.items()
            for key, flag in choices.items() if flag is True or solver.boolean_value(flag)}


def slot_windows(schedule, rid, sid):
    if not sid:
        return ()
    parent = schedule.graph.resources[rid]
    spans = [interval_window(a, b, schedule.shift, schedule.plan.plant_timezone) for a, b in parent.unavailable_windows]
    spans.extend((shift_second(a, schedule.shift), shift_second(b, schedule.shift))
                 for a, b in schedule.slot_model["slot_windows"][sid])
    return [(a, b, schedule.assume("unavailable_windows", rid, slot_id=sid, start_s=a, end_s=b)) for a, b in spans]


def slot_timing(schedule, right, switch, arc, windows):
    duration = 0 if right.locked else switch
    if not right.locked:
        schedule.model.add(right.start >= schedule.earliest + duration).only_enforce_if(arc)
    for a, b, active in windows:
        before = schedule.model.new_bool_var("slot_before_outage")
        schedule.model.add(right.end <= a).only_enforce_if([active, arc, before])
        schedule.model.add(right.start >= b + duration).only_enforce_if([active, arc, ~before])
