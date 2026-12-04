"""Build and materialize the flow sequencing model."""

from collections import Counter
from dataclasses import dataclass
from typing import Any

from iuos.domain.flow_instances import flow_key, flow_task_index, route_instance
from iuos.domain.flow_requirements import line_qualified, visit_requirements

from ._cp_freeze import freeze_breaks
from ._flow_isolation_constraints import isolate_lines
from ._flow_parallel import parallel_lines, final_windows
from ._flow_sequence_setup import _bounded_runs, _changeover_slots
from ._flow_setup_history import history_state
from ._flow_buffers import add_flow_buffers
from ._flow_lots import add_flow_lots
from ._execution_windows import shift_progress


FLOW_GOALS = {"changeover": "changeover_cost_then_completion", "makespan": "fastest_completion",
              "reschedule_stable": "reschedule_stable"}


@dataclass
class FlowModel:
    units: dict
    times: dict
    locks: dict
    parallel: dict
    ordered: dict
    cost: Any
    finish: Any
    max_cost: int
    tardiness: dict
    lots: tuple

    def freeze(self, model, scene, anchors):
        if not anchors:
            return ()
        return freeze_breaks(model, anchors, self.assignments(scene, anchors.keys()))

    def assignments(self, scene, keys):
        visits = flow_task_index(self.units.values())
        assignments = {}
        for key in keys & self.times.keys():
            stage, uid = visits[key]
            choices = {rid: selected[uid] for rid, (selected, _, _) in self.parallel.items()
                       if scene["lines"][rid]["stage"] == stage and uid in selected}
            choices.update({rid: 1 for rid in self.ordered if scene["lines"][rid]["stage"] == stage})
            assignments[key] = self.times[key][0], choices
        return assignments


def _task_times(model, units, horizon, locks):
    times = {}
    for key in flow_task_index(units.values()):
        lock = locks.get(key)
        lower = min(0, lock.start) if lock and lock.slot_id else 0
        times[key] = model.new_int_var(lower, horizon, f"{key}:start"), model.new_int_var(0, horizon, f"{key}:end")
    return times


def _ordered_line(model, scene, units, name, starts, ends, finish, variable_duration, locks, guard):
    ids = list(starts)
    count = len(ids)
    line = scene["lines"][name]
    label = line["stage"]
    if any(not line_qualified(name, line, visit_requirements(units[uid], label)) for uid in ids):
        model.add_bool_or([])
    if not count:
        if label == scene["stages"][-1]:
            model.add(finish == 0)
        return [], [], []
    table = scene["setup"][label]
    slots = [model.new_int_var(0, count - 1, f"{label}:{k}:unit") for k in range(count)]
    model.add_all_different(slots)
    codes = {key: ix for ix, key in enumerate(table)}
    values = [codes[units[uid]["attributes"][label]] for uid in ids]
    prior = sorted((lock.start, ids.index(lock.unit_id)) for lock in locks.values() if lock.stage == label)
    prefix = [values[ix] for _, ix in prior]
    for k, (_, ix) in enumerate(prior):
        model.add(slots[k] == ix)
    kinds = []
    slot_starts = []
    slot_ends = []
    unit_starts = list(starts.values())
    horizon = scene["horizon_s"]
    for k, choice in enumerate(slots):
        begin = model.new_int_var(0, horizon, f"{label}:{k}:slot_start")
        kind = model.new_int_var(0, len(codes) - 1, f"{label}:{k}:slot_kind")
        model.add_element(choice, unit_starts, begin)
        model.add_element(choice, values, kind)
        kinds.append(kind)
        slot_starts.append(begin)
        if variable_duration:
            end = model.new_int_var(0, horizon, f"{label}:{k}:slot_end")
            model.add_element(choice, list(ends.values()), end)
            slot_ends.append(end)
        else:
            slot_ends.append(begin + line["cycle_s"])
    occupied = guard("resource_non_overlap", name, capacity=1)
    costs = _changeover_slots(model, table, label, line["initial_setup"], kinds, slot_starts, slot_ends, len(prefix), occupied)
    if name in scene["run_length_bounds"]:
        _bounded_runs(model, kinds, len(codes), scene["run_length_bounds"][name], prefix)
    if label == scene["stages"][-1]:
        model.add(finish == slot_ends[-1])
        for rule in scene["sliding_window_caps"]:
            source = [int(rule["option"] in units[uid]["options"]) for uid in ids]
            load = [model.new_bool_var(f"{label}:{i}:{rule['option']}") for i in range(count)]
            for choice, value in zip(slots, load):
                model.add_element(choice, source, value)
            size = rule["window"]
            for k in range(count - size + 1):
                model.add(sum(load[k:k + size]) <= rule["limit"])
    return ids, slots, costs


def _reserve_external(model, scene, starts, ends, parallel, reservations, guard):
    for line, begin, finish in reservations:
        if line not in scene["lines"]:
            continue
        stage = scene["lines"][line]["stage"]
        if begin is not None and finish is not None and begin < finish and (finish <= 0 or begin >= scene["horizon_s"]):
            continue
        active = guard("resource_window", line, start_s=begin, end_s=finish)
        for unit, start in starts[stage].items():
            selected = parallel[line][0].get(unit) if line in parallel else True
            if selected is None:
                continue
            if begin is None or finish is None or begin >= finish:
                model.add_bool_or([]).only_enforce_if([selected, active])
            else:
                before = model.new_bool_var(f"reservation:{line}:{unit}:{begin}")
                model.add(ends[stage][unit] <= begin).only_enforce_if([selected, active, before])
                model.add(start >= finish).only_enforce_if([selected, active, ~before])


def _line_quotas(model, scene, parallel, ordered, guard):
    for rid, line in scene["lines"].items():
        quota = line.get("shift_quota")
        if quota is not None:
            selected = sum(parallel[rid][0].values()) if rid in parallel else len(ordered[rid][0])
            reserved = scene.get("reserved_units", {}).get(rid, 0)
            model.add(selected + reserved <= quota).only_enforce_if(guard("shift_quota", rid, shift_quota=quota))


def _validate_flow(scene):
    from ._strategy import CoverageError
    held = scene.get("isolated_stations", {})
    unsupported = [rid for rid, line in scene["lines"].items() if line.get("capacity", 1) - len(held.get(rid, ())) > 1
                   and len(scene.get("resource_slots", {}).get(rid, {})) != line["capacity"]]
    if unsupported:
        raise CoverageError("flow_sequence", {"multi_capacity_resource": unsupported})
    units = {unit["id"]: unit for unit in scene["units"]}
    if len(units) != len(scene["units"]):
        raise ValueError("Flow scene has duplicate unit IDs")
    order_counts = Counter(unit["order"] for unit in units.values())
    orders = scene["orders"]
    due = {order["id"]: order["due_s"] for order in orders}
    if len(orders) != len(due):
        raise ValueError("Flow scene has duplicate order IDs")
    if order_counts.keys() - due.keys() or any(order_counts[o["id"]] != o["quantity"] for o in orders):
        raise ValueError("Flow order quantities must match assigned units")
    line_stages = [line["stage"] for line in scene["lines"].values()]
    if set(line_stages) != set(scene["stages"]):
        raise ValueError("Flow requires at least one physical line for each stage")
    return units, due


def _deadlines(model, units, ends, deadlines, horizon, soft, guard):
    tardiness = {}
    for order, due in deadlines.items():
        related = [end for unit, end in ends.items() if units[unit]["order"] == order]
        if soft:
            late = model.new_int_var(0, horizon + max(0, -due), f"late:{order}")
            model.add_max_equality(late, [0, *(end - due for end in related)])
            tardiness[order] = late
        else:
            active = guard("deadline", order, due_s=due)
            for end in related:
                model.add(end <= due).only_enforce_if(active)
    return tardiness


def build_flow_model(model, scene, executions, reservations, as_of, soft, guard):
    units, due = _validate_flow(scene)
    if scene.get("resource_slots"):
        scene = dict(scene, slot_parent_windows=reservations)
    first, last = scene["stages"][0], scene["stages"][-1]
    groups = {stage: [rid for rid, line in scene["lines"].items() if line["stage"] == stage] for stage in scene["stages"]}
    ordered_names = {stage: ids[0] for stage, ids in groups.items() if stage != first and len(ids) == 1
                     and ids[0] not in scene.get("resource_slots", {})
                     and not scene["lines"][ids[0]].get("isolated_setup_history")}
    stages = {stage: [unit for unit, row in units.items() if stage in row["route"]] for stage in scene["stages"]}
    horizon = scene["horizon_s"]
    locks, frontiers = shift_progress(scene, executions, as_of)
    if scene.get("resource_slots"):
        scene["earliest_slot_start"] = min((r.start for r in locks.values()), default=0)
    times = _task_times(model, units, horizon, locks)
    start, end = {}, {}
    for stage, ids in stages.items():
        start[stage] = {uid: times[flow_key(units[uid], stage)][0] for uid in ids}
        end[stage] = {uid: times[flow_key(units[uid], stage)][1] for uid in ids}
        for uid in ids:
            lock = locks.get(flow_key(units[uid], stage))
            if lock:
                active = guard("execution", f"{stage}/{uid}", line=lock.line, start_s=lock.start, end_s=lock.end)
                model.add(start[stage][uid] == lock.start).only_enforce_if(active)
                model.add(end[stage][uid] == lock.end).only_enforce_if(active)
            else:
                frontier = max(frontiers.get(None, 0), frontiers.get(ordered_names.get(stage), 0))
                if frontier:
                    model.add(start[stage][uid] >= frontier)
                if stage in ordered_names:
                    model.add(end[stage][uid] == start[stage][uid] + scene["lines"][ordered_names[stage]]["cycle_s"])
    late = _deadlines(model, units, end[last], due, horizon, soft, guard)
    lots = add_flow_lots(model, scene, times, guard)
    parallel = {}
    for stage in groups.keys() - ordered_names.keys():
        parallel.update(parallel_lines(model, scene, stage, units, start[stage], end[stage], locks, frontiers, guard))
    isolate_lines(model, scene, parallel, stages, guard)
    _reserve_external(model, scene, start, end, parallel, reservations, guard)
    finish = model.new_int_var(0, horizon, "flow_finish")
    adjusted = {lock.stage for lock in locks.values() if lock.end - lock.start != scene["lines"][lock.line]["cycle_s"]}
    ordered = {name: _ordered_line(model, scene, units, name, start[stage], end[stage], finish, stage in adjusted, locks, guard)
               for stage, name in ordered_names.items()}
    if last not in ordered_names:
        model.add_max_equality(finish, [0, *end[last].values()])
        final_windows(model, scene, units, start[last])
    _line_quotas(model, scene, parallel, ordered, guard)
    add_flow_buffers(model, scene, units, start, end, guard)
    costs = [cost for _, _, terms in [*parallel.values(), *ordered.values()] for cost in terms]
    max_cost = sum(
        len(ids) * max((change["cost"] for row in scene["setup"][stage].values() for change in row.values()), default=0)
        for stage, ids in stages.items()
    )
    return FlowModel(units, times, locks, parallel, ordered, sum(costs), finish, max_cost, late, lots)


def _sequences(solver, parallel, ordered, slots):
    for name, (_, arcs, _) in parallel.items():
        for sid, edges in (arcs.items() if name in slots else [(None, arcs)]):
            successors = {before: after for (before, after), flag in edges.items() if solver.boolean_value(flag)}
            sequence = []
            uid = successors.get(None)
            while uid is not None:
                sequence.append(uid)
                uid = successors[uid]
            yield name, sid, sequence
    for name, (ids, order, _) in ordered.items():
        yield name, None, [ids[solver.value(slot)] for slot in order]


def materialize_stages(scene, data: FlowModel, solver) -> dict:
    stages = {}
    slots = scene.get("resource_slots", {})
    for name, sid, sequence in _sequences(solver, data.parallel, data.ordered, slots):
        line = scene["lines"][name]
        stage = line["stage"]
        if sid:
            line = dict(line, initial_setup=slots[name][sid], isolated_setup_history=scene.get("slot_history", {}).get(sid, ()))
        previous, preceding = line["initial_setup"], None
        rows = stages.setdefault(name, [])
        for uid in sequence:
            value = data.units[uid]["attributes"][stage]
            previous, _, _ = history_state(line, preceding, uid, previous, 0)
            setup = scene["setup"][stage][previous][value]
            key = flow_key(data.units[uid], stage)
            identity = route_instance(data.units[uid], stage) if data.units[uid].get("operation_instances") else {}
            if lock := data.locks.get(key):
                identity = dict(lock.identity)
            if sid:
                identity.update(slot_id=sid, segment_id=scene["segment_id"])
            rows.append({
                **identity, "unit": uid,
                "start_s": solver.value(data.times[key][0]),
                "end_s": solver.value(data.times[key][1]),
                "setup_from": previous,
                "setup_to": value,
                "setup_s": setup["seconds"],
                "setup_cost": setup["cost"],
            })
            previous, preceding = value, uid
    for name in slots:
        stages[name].sort(key=lambda r: (r["start_s"], r["unit"], r["operation_instance_id"]))
    return stages
