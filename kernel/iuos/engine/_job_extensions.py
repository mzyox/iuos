"""Opt-in discrete operation clocks, transition occupancy and arrival-rate constraints."""

from math import isfinite

from iuos.domain.discrete_extensions import discrete_active
from iuos.domain.discrete_records import assignment_matches
from iuos.domain.instances import instance_key
from ._schedule_time import interval_window
from ._strategy import CoverageError


def energy_cost(resource, duration):
    cost = resource.metrics.get("power_kw", 0.0) * duration / 3600 + resource.metrics.get("cycle_cost", 0.0)
    return round(max(0, cost) * 100) if isfinite(cost) else 0


def processing_intervals(schedule, task):
    """All simultaneous roles use the primary's clock, including for resource-specific power."""
    model, spec = schedule.model, task.spec
    cycles = spec.parameters.get("resource_cycle_s") if schedule.extended else None
    primary = {rid: used for rid, used in task.choices.items() if cycles and rid in cycles}
    duration = spec.processing_s
    if cycles:
        model.add_exactly_one(primary.values())
        duration = model.new_int_var(min(cycles.values()), max(cycles.values()), "chosen_cycle")
        model.add(duration == sum(cycles[rid] * used for rid, used in primary.items()))
    for rid, used in task.choices.items():
        resource = schedule.graph.resources[rid]
        label = f"{task.order_id}/{spec.operation_instance_id}/{rid}"
        schedule.intervals[rid].append(model.new_optional_interval_var(task.start, duration, task.end, used, label))
        if not cycles or rid in primary:
            schedule.costs.append(energy_cost(resource, cycles[rid] if cycles else duration) * used)
            continue
        for machine, selected in primary.items():
            price = energy_cost(resource, cycles[machine])
            if price:
                paired = model.new_bool_var(f"{label}/with/{machine}")
                model.add_min_equality(paired, [used, selected])
                schedule.costs.append(price * paired)


def _outages(schedule, rid):
    return [interval_window(a, b, schedule.shift, schedule.plan.plant_timezone)
            for a, b in schedule.graph.resources[rid].unavailable_windows]


def _lock_checks(schedule, task, record):
    graph, spec = schedule.graph, task.spec
    assigned = task.locked.resource_ids
    cycles = spec.parameters.get("resource_cycle_s")
    if cycles and (record.resource_id not in cycles or len(set(assigned).intersection(cycles)) != 1):
        raise CoverageError("discrete_job_shop", {"resource_cycle_s": [spec.operation_instance_id]})
    if not assignment_matches(graph, assigned, spec):
        raise CoverageError("discrete_job_shop", {"resource_assignment": [spec.operation_instance_id]})
    for rid in assigned:
        for start, end in _outages(schedule, rid):
            if task.start < end and start < task.end:
                active = schedule.assume("unavailable_windows", rid, start_s=start, end_s=end)
                schedule.model.add_bool_or([]).only_enforce_if(active)
    schedule.model.add(task.end <= schedule.plan.horizon_s).only_enforce_if(schedule.horizon)


def _transition(schedule, task, previous, seconds, arc, outages):
    if previous:
        schedule.model.add(task.start >= previous.end + (0 if task.locked else seconds)).only_enforce_if(arc)
    if task.locked:
        return
    schedule.model.add(task.start >= schedule.earliest + seconds).only_enforce_if(arc)
    for a, b in outages:
        before = schedule.model.new_bool_var("setup_before_outage")
        schedule.model.add(task.end <= a).only_enforce_if([arc, before])
        schedule.model.add(task.start >= b + seconds).only_enforce_if([arc, ~before])


def _sequence(schedule, operation, table, tasks):
    model, graph = schedule.model, schedule.graph
    machines = {rid for t in tasks for rid in (t.locked.resource_ids if t.locked else t.choices)}
    if not machines:
        return  # Unsatisfied resource_assignment already rules out this branch.
    if len(machines) != 1:
        raise CoverageError("discrete_job_shop", {"sequence_setup": [operation]})
    rid, = machines
    outages = _outages(schedule, rid)
    families = {u["order_id"]: u["attributes"][operation] for u in graph.units
                if operation in u["attributes"] and u["unit_kind"] == "primary"}
    kinds = [graph.resources[rid].initial_setup, *(families[t.order_id] for t in tasks)]
    nodes = [None, *tasks]
    arcs = []
    for i, previous in enumerate(nodes):
        for j, task in enumerate(nodes):
            if i == j:
                continue
            arc = model.new_bool_var(f"{rid}/{i}->{j}")
            arcs.append((i, j, arc))
            if task is None:
                continue
            change = table[kinds[i]][kinds[j]]
            _transition(schedule, task, previous, change["duration_s"], arc, outages)
            schedule.costs.append(change["cost"] * arc)
    model.add_circuit(arcs)


def add_discrete_rules(schedule):
    actuals = {instance_key(r): r for r in schedule.graph.executions.values() if r.assignment_locked()}
    for key, task in schedule.tasks.items():
        if task.locked:
            _lock_checks(schedule, task, actuals[key])
    for op, table in schedule.graph.flow_rules.get("sequence_setup", {}).items():
        if not any(c["duration_s"] or c.get("cost", 0) for targets in table.values() for c in targets.values()):
            continue
        visits = [task for task in schedule.tasks.values() if task.spec.operation_id == op]
        if visits:
            _sequence(schedule, op, table, visits)


def intake_limits(model, graph, buffer, pairs, tasks, assume):
    """One upstream completion contributes all its pieces to [arrival, arrival + width)."""
    if not discrete_active(graph) or not buffer.intake_window_s:
        return [1] * len(pairs)
    width = buffer.intake_window_s
    active = assume("buffer_intake_window", buffer.buffer_id, intake_window_s=width, intake_limit=buffer.intake_limit)
    intervals, pieces = [], []
    for source, sink in pairs:
        if not source:
            raise CoverageError("discrete_job_shop", {"buffer_intake_window": [buffer.buffer_id]})
        quantity = graph.orders[sink[0]].quantity
        pieces.append(quantity)
        intervals.append(model.new_optional_fixed_size_interval_var(tasks[source].end, width, active,
                                                                   f"{buffer.buffer_id}/{sink[0]}/arrival"))
    model.add_cumulative(intervals, pieces, buffer.intake_limit)
    return pieces
