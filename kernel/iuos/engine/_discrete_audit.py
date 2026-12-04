"""Refute v1.1 discrete timing, family sequences, quantities and price claims from the source cut."""

from collections import defaultdict
from math import ceil, isfinite

from iuos.domain.instances import instance_key, instance_reference
from iuos.domain.strategy_coverage import COVERAGE_DISCRETE

from ._execution_windows import shift_second
from ._schedule_time import interval_window


def discrete(graph):
    return graph.constraint_coverage_version == COVERAGE_DISCRETE


def processing_seconds(graph, op, spec):
    if not discrete(graph) or "resource_cycle_s" not in spec.parameters:
        return spec.processing_s
    cycles = spec.parameters["resource_cycle_s"]
    primaries = [rid for rid in op.resource_ids if graph.resources[rid].dimension == "equipment"]
    if len(primaries) != 1:
        return 0
    duration = cycles.get(primaries[0])
    return duration if type(duration) is int and duration > 0 else 0


def _energy(graph, op):
    price = 0
    for rid in op.resource_ids:
        metrics = graph.resources[rid].metrics
        cost = metrics.get("power_kw", 0) * op.duration_s / 3600 + metrics.get("cycle_cost", 0)
        if not isfinite(cost):
            raise ValueError(f"Nonfinite resource cost on {rid}")
        price += round(max(0, cost)*100)
    return price


def _transitions(graph, plan, origin):
    """Sort ISO instants independently so the order of the candidate array has no effect."""
    labels = defaultdict(set)
    for unit in graph.units:
        for stage, family in unit["attributes"].items():
            if stage in graph.flow_rules["sequence_setup"]:
                labels[unit["order_id"], stage].add(family)
    sequences = defaultdict(list)
    for op in plan.operations:
        matrix = graph.flow_rules["sequence_setup"].get(op.operation_id)
        if matrix and any(x["duration_s"] or x.get("cost") for row in matrix.values() for x in row.values()):
            rid, = op.resource_ids
            sequences[rid].append(op)
    for rid, rows in sequences.items():
        resource = graph.resources[rid]
        previous = resource.initial_setup
        prior = None
        for op in sorted(rows, key=lambda r: (shift_second(r.starts_at, origin), instance_key(r))):
            current, = labels[op.order_id, op.operation_id]
            transition = graph.flow_rules["sequence_setup"][op.operation_id][previous][current]
            yield op, prior, resource, transition["duration_s"], transition["cost"]
            previous, prior = current, op


def transition_price(graph, plan, origin):
    return sum(cost for *_, cost in _transitions(graph, plan, origin)) if discrete(graph) else 0


def _setup_checks(z3, graph, plan, times, locked, origin, earliest):
    for op, prior, resource, setup, price in _transitions(graph, plan, origin):
        key = instance_key(op)
        start, end = times[key]
        begin = start if key in locked else start - setup
        details = dict(invariant="sequence_setup", resource_id=resource.resource_id, operation=key,
                       setup_s=setup, setup_cost=price)
        yield resource.capacity == 1 and resource.dimension == "equipment", details
        if key not in locked:
            yield begin >= earliest, details
        if prior:
            yield begin >= times[instance_key(prior)][1], details
        for left, right in resource.unavailable_windows:
            a, b = interval_window(left, right, origin, plan.plant_timezone)
            yield z3.And(a < b, z3.Or(end <= a, b <= begin)), dict(details, outage=(a, b))


def _arrivals(graph, zone, scheduled):
    physical, = [b for b in graph.buffers if b["buffer_id"] == zone.buffer_id]
    for oid, order in graph.orders.items():
        process = graph.processes[order.process_key]
        src, dst = [instance_reference(process.operations, label) for label in (zone.upstream, zone.downstream)]
        source, target = scheduled[oid][src], scheduled[oid][dst]
        for step, field in ((source, "upstream_ids"), (target, "downstream_ids")):
            if len(set(step[0].resource_ids).intersection(physical[field])) != 1:
                raise ValueError(f"Transfer endpoint differs from {zone.buffer_id}/{oid}")
        yield source[2], target[1], order.quantity


def _buffer_checks(z3, graph, scheduled):
    for zone in graph.planning.inter_stage_buffers:
        width, limit = zone.intake_window_s, zone.intake_limit
        if not (width or limit):
            continue
        moves = list(_arrivals(graph, zone, scheduled))
        details = dict(buffer_id=zone.buffer_id, intake_window_s=width, intake_limit=limit)
        for begin, _, _ in moves:
            intake = z3.Sum([z3.If(z3.And(begin <= a, a < begin + width), q, 0) for a, _, q in moves])
            load = z3.Sum([z3.If(z3.And(a <= begin, begin < b), q, 0) for a, b, q in moves])
            yield intake <= limit, dict(details, invariant="buffer_intake_window")
            yield load <= zone.capacity, dict(details, invariant="finite_buffer", capacity=zone.capacity)


def _source_checks(graph, match_roles):
    """A replacement schedule must account for every retained physical identity."""
    owners = {u["unit_id"]: u["order_id"] for u in graph.units}
    for records in (graph.schedules, graph.executions):
        known = set()
        for row in records.values():
            key = instance_key(row)
            order = graph.orders[key[0]]
            process = graph.processes[order.process_key]
            spec, = [op for op in process.operations if op.operation_instance_id == key[1]]
            bound = (key not in known and row.operation_id == spec.operation_id
                     and row.route_version == spec.route_version and row.visit_index == spec.visit_index
                     and (not spec.unit_id or spec.unit_id == row.unit_id)
                     and (not row.unit_id or owners.get(row.unit_id) == row.order_id and order.quantity == 1))
            known.add(key)
            yield bound, dict(invariant="operation_coverage", operation=key)
            if records is graph.schedules:
                group = [graph.resources[rid] for rid in row.resource_ids]
                roles = sorted(set(spec.required_roles))
                valid = (row.quantity in (None, order.quantity) and len(group) == len(set(row.resource_ids))
                         and (match_roles(group, roles) if roles else len(group) == 1)
                         and all(r.capabilities.issuperset(spec.required_capabilities) for r in group))
                yield valid, dict(invariant="resource_qualified", allocation=row.allocation_id)


def _actual_checks(z3, graph, scheduled, origin):
    records = {instance_key(row): row for row in graph.executions.values() if row.assignment_locked()}
    for key, row in records.items():
        op, start, end = scheduled[key[0]][key[1]]
        process = graph.processes[graph.orders[key[0]].process_key]
        spec, = [v for v in process.operations if v.operation_instance_id == key[1]]
        if "resource_cycle_s" in spec.parameters:
            equipment = [rid for rid in op.resource_ids if graph.resources[rid].dimension == "equipment"]
            yield equipment == [row.resource_id], dict(invariant="resource_cycle_s", operation=key)
        if row.state == "completed":
            yield row.completed_quantity == graph.orders[key[0]].quantity, dict(invariant="execution_progress", operation=key)
        for rid in op.resource_ids:
            for left, right in graph.resources[rid].unavailable_windows:
                a, b = interval_window(left, right, origin, plan.plant_timezone)
                yield z3.Or(end <= a, b <= start), dict(invariant="resource_available", operation=key, resource=rid)
    observed = defaultdict(set)
    for row in graph.buffer_events:
        zone, = [b for b in graph.planning.inter_stage_buffers if b.buffer_id == row["buffer_id"]]
        oid = row["order_id"]
        src = instance_reference(graph.processes[graph.orders[oid].process_key].operations, zone.upstream)
        record = records[oid, src]
        units = observed[row["buffer_id"], oid, src]
        uid = row["unit_id"]
        valid = (row["kind"] == "buffer_enter" and uid not in units and row["completed_quantity"] == 1
                 and any(u["unit_id"] == uid and u["order_id"] == oid for u in graph.units)
                 and record.state == "completed" and record.operation_id == row["operation_id"]
                 and row.get("resource_id", record.resource_id) == record.resource_id
                 and row.get("visit_index", record.visit_index) == record.visit_index
                 and row.get("route_version", record.route_version) == record.route_version
                 and row.get("operation_instance_id", src) == src
                 and shift_second(record.actual_ends_at, origin) == shift_second(row["occurred_at"], origin))
        units.add(uid)
        yield valid, dict(invariant="buffer_intake_window", event_id=row["event_id"])
    for (bid, oid, _), units in observed.items():
        yield len(units) == graph.orders[oid].quantity, dict(invariant="buffer_intake_window", buffer_id=bid)


def discrete_checks(z3, graph, plan, operations, locked, origin, earliest, match_roles):
    if not discrete(graph):
        return
    times, cost, span = {}, 0, 0
    for op in plan.operations:
        key = instance_key(op)
        _, a, b = operations[key[0]][key[1]]
        times[key] = a, b
        typed = all(type(getattr(op, k)) is int for k in (
            "visit_index", "start_s", "end_s", "duration_s", "start_min", "end_min", "duration_min"))
        yield typed and op.quantity is None, dict(invariant="operation_coverage", operation=key)
        span = max(span, shift_second(op.ends_at, origin) - earliest)
        if key not in locked:
            cost += _energy(graph, op)
            expected = (ceil(op.start_s/60), ceil(op.end_s/60), ceil(op.duration_s/60))
            yield (op.start_min, op.end_min, op.duration_min) == expected, dict(invariant="timing", operation=key)
    yield from _source_checks(graph, match_roles)
    yield from _actual_checks(z3, graph, operations, origin)
    yield from _buffer_checks(z3, graph, operations)
    yield from _setup_checks(z3, graph, plan, times, locked, origin, earliest)
    cost += transition_price(graph, plan, origin)
    score = {"makespan": span, "energy": cost, "makespan_energy": span*100 + cost*60,
             "reschedule_stable": span+cost}[plan.objective]
    reported = (plan.total_cost, plan.makespan_s, plan.makespan_min, plan.objective_score)
    yield all(type(x) is int for x in reported) and reported == (cost, span, ceil(span/60), score), dict(
        invariant="objective", expected_cost=cost, expected_makespan_s=span, expected_score=score)
