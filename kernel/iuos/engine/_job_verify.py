"""Refute counterexamples to a concrete dispatch plan using Z3."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from itertools import combinations

from iuos.domain import CandidatePlan, SemanticGraph, VerificationCertificate, sha256_hex
from iuos.domain.assembly import assembly_mode
from iuos.domain.instances import instance_fields, instance_key, instance_reference
from iuos.domain.plan_identity import plan_digest

from ._assembly_job_audit import job_visits
from ._discrete_audit import discrete, discrete_checks, processing_seconds
from ._execution_windows import shift_second
from ._job_held import held_station_checks
from ._job_isolation import buffer_transfers, job_graph, split_order
from ._job_selection import proposed_units
from ._job_inventory import inventory_checks
from ._marriage_audit import candidate_checks
from ._shift_quota import quota_checks
from ._job_progress import completed_keys, job_reservations, locked_jobs
from ._schedule_time import effective_due_seconds, interval_window, job_clock, operation_seconds
from .graph_sync import exceeds_temperature, latest_telemetry, telemetry_rejection
from ._standby import active_control_conflict, standby_conflict
from .st_codegen import control_operations, generate_structured_text, plc_resources, prove_st_interlocks, st_proof_model


_INVARIANTS = ("plan_scope", "operation_coverage", "timing", "resource_available", "resource_qualified",
               "precedence", "non_overlap", "deadline", "execution_progress", "finite_buffer",
               "min_lag", "max_wait", "time_phased_material", "tardiness", "buffer_fifo_order", "shift_quota")


@dataclass(frozen=True)
class _Check:
    valid: object
    details: dict


def _check(invariant, condition, **details):
    return _Check(condition, {"invariant": invariant, **details})


def _roles_matched(resources, expected_roles):
    if not expected_roles:
        return not resources
    if len(resources) != len(expected_roles):
        return False
    target = expected_roles[0]
    for index, resource in enumerate(resources):
        if resource.matches_role(target) and _roles_matched(resources[:index] + resources[index + 1:], expected_roles[1:]):
            return True
    return False


def _operation_checks(z3, operation, spec, graph, latest, window, limit, origin, earliest, plan):
    subject = {"order_id": operation.order_id, "operation_id": operation.operation_id}
    start, end = window
    legacy = operation.start_s is None and operation.end_s is None and not operation.duration_s
    duration = operation.duration_min * 60 if legacy else operation.duration_s
    yield _check("timing", type(duration) is int and type(spec.processing_s) is int
                 and type(spec.min_lag_s) is int and spec.min_lag_s >= 0, **subject)
    expected = processing_seconds(graph, operation, spec)
    rule = "resource_cycle_s" if discrete(graph) and "resource_cycle_s" in spec.parameters else "timing"
    yield _check(rule, z3.And(start >= earliest, end - start == expected,
                                  duration == expected, duration > 0,
                                  end <= plan.horizon_s if plan.horizon_s else True), **subject)
    try:
        times = tuple(origin + timedelta(seconds=value) for value in operation_seconds(operation))
        coherent = times == tuple(datetime.fromisoformat(value) for value in (operation.starts_at, operation.ends_at))
    except (OverflowError, TypeError, ValueError):
        coherent = False
    yield _check("timing", coherent, field="calendar", **subject)
    assigned = []
    for resource_id in operation.resource_ids:
        resource = graph.resources.get(resource_id)
        temperature = resource.metrics.get("spindle_temp_c") if resource else None
        sample = latest.get(resource_id)
        issue = telemetry_rejection(resource, sample) if resource is not None else None
        yield _check("resource_available", resource is not None and resource.is_available()
                     and not issue and not exceeds_temperature(temperature, limit),
                     resource_id=resource_id, stale=sample is not None and bool(issue), telemetry_error=issue, **subject)
        if resource:
            assigned.append(resource)
            yield _check("resource_qualified", resource.capabilities.issuperset(spec.required_capabilities),
                         resource_id=resource_id, **subject)
            for u_start_iso, u_end_iso in resource.unavailable_windows:
                try:
                    u_start, u_end = (interval_window(u_start_iso, u_end_iso, origin, plan.plant_timezone)
                                      if origin is not None else (None, None))
                except (OverflowError, TypeError, ValueError):
                    u_start, u_end = None, None
                if u_start is None or u_end is None or u_end < u_start:
                    valid = False
                elif u_end == u_start:
                    valid = True
                else:
                    valid = z3.Or(end <= u_start, u_end <= start)
                yield _check("resource_available", valid, resource_id=resource_id,
                             unavailable_window=(u_start_iso, u_end_iso), **subject)
    expected_roles = sorted(set(spec.required_roles))
    valid_roles = len(assigned) == len(operation.resource_ids) and (
        _roles_matched(assigned, expected_roles) if expected_roles else len(assigned) == 1
    )
    yield _check("resource_qualified", valid_roles and len(set(operation.resource_ids)) == len(operation.resource_ids),
                 resource_ids=operation.resource_ids, **subject)


def _capacity_checks(z3, graph, windows, assignments, origin, plan):
    reserved = defaultdict(list)
    for booking, a, b in job_reservations(graph, windows, origin, plan):
        for rid in set(booking.resource_ids) & assignments.keys():
            if a is None or b is None or b < a:
                yield _check("non_overlap", False, resource_id=rid, existing_allocation_id=booking.allocation_id)
            elif b > a:
                reserved[rid].append((booking, a, b))
    for rid, assigned in sorted(assignments.items()):
        resource = graph.resources.get(rid)
        capacity = resource.capacity if resource else 1
        if capacity == 1:
            for (left, a, b), (right, c, d) in combinations(assigned, 2):
                yield _check("non_overlap", z3.Or(b <= c, d <= a), resource_id=rid, operations=[left, right])
            for booking, c, d in reserved[rid]:
                for key, a, b in assigned:
                    yield _check("non_overlap", z3.Or(b <= c, d <= a), resource_id=rid,
                                 existing_allocation_id=booking.allocation_id,
                                 operations=[key, (booking.order_id, booking.operation_id)])
        else:
            events = {windows[key][0] for key, _, _ in assigned} | {a for _, a, _ in reserved[rid]}
            for t in sorted(events):
                used = sum(a <= t < b for _, a, b in reserved[rid])
                load = z3.Sum([z3.If(z3.And(a <= t, t < b), 1, 0) for _, a, b in assigned])
                yield _check("non_overlap", load <= max(0, capacity - used), resource_id=rid, time_s=t)


def _transfer_checks(z3, process, graph, scheduled, spec, order_id, completed, fixed):
    resolve = lambda ref: instance_reference(process.operations, ref)
    definitions = {op.operation_instance_id: op for op in process.operations}
    buffered = [(before, after, b.min_lag_s) for b in graph.planning.inter_stage_buffers
                for before, after in buffer_transfers(graph, order_id, b)]
    if spec.min_lag_s and not spec.predecessor_ids:
        outgoing = {op.operation_instance_id for op in process.operations if spec.operation_instance_id in map(resolve, op.predecessor_ids)}
        outgoing.update(after for before, after, _ in buffered if before == spec.operation_instance_id and after in definitions)
        anchored = any("max_wait_s" in definitions[key].parameters for key in outgoing)
        if "max_wait_s" in spec.parameters:
            anchored |= any(after == spec.operation_instance_id and before in definitions for before, after, _ in buffered)
        yield _check("timing", anchored, order_id=order_id, operation_id=spec.operation_instance_id)
    start = scheduled[spec.operation_instance_id][1]
    incoming = {resolve(ref) for ref in spec.predecessor_ids}
    if "max_wait_s" in spec.parameters:
        incoming.update(before for before, after, _ in buffered if after == spec.operation_instance_id and before in definitions)
    for previous in sorted(incoming):
        details = dict(order_id=order_id, predecessor_id=previous, operation_id=spec.operation_instance_id)
        if previous not in scheduled or previous not in definitions:
            yield _check("precedence", False, **details)
            continue
        elapsed = start - scheduled[previous][2]
        lower = spec.min_lag_s
        if "max_wait_s" in spec.parameters:
            for before, after, buffer_lag in buffered:
                if (before, after) == (previous, spec.operation_instance_id):
                    lower = max(lower, buffer_lag)
            lower = max(lower, definitions[previous].min_lag_s)
            maximum = spec.parameters["max_wait_s"]
            yield _check("max_wait", z3.And(elapsed >= lower, elapsed <= maximum),
                         min_lag_s=lower, max_wait_s=maximum, **details)
        ordered = elapsed >= lower if not fixed or (order_id, previous) in completed else False
        yield _check("min_lag" if lower else "precedence", ordered, min_lag_s=lower, **details)


def _order_checks(z3, order_id, scheduled, locked, graph, latest, limit, origin, earliest, plan, visits):
    order = graph.orders.get(order_id)
    process = graph.processes.get(order.process_key) if order else None
    required = visits.get(order_id, ()) if visits is not None else process.operations if process else ()
    specs = {spec.operation_instance_id: spec for spec in required}
    complete = process is not None and specs.keys() == scheduled.keys() and len(specs) == len(required)
    yield _check("operation_coverage", complete, order_id=order_id,
                 missing=sorted(specs.keys() - scheduled.keys()), extra=sorted(scheduled.keys() - specs.keys()))
    completed = completed_keys(graph)
    due = effective_due_seconds(order, origin, plan.plant_timezone) if order else None
    for operation_id, (operation, start, end) in scheduled.items():
        if operation_id not in specs:
            continue
        spec = specs[operation_id]
        yield _check("operation_coverage", operation.operation_id == spec.operation_id and
                     operation.visit_index == spec.visit_index and (not spec.unit_id or operation.unit_id == spec.unit_id),
                     operation_instance_id=operation_id)
        fixed = locked.get((order_id, operation_id))
        if fixed:
            yield _check("execution_progress", operation == fixed, order_id=order_id, operation_id=operation_id)
            if discrete(graph):
                roles = sorted(set(spec.required_roles))
                resources = [graph.resources[rid] for rid in operation.resource_ids]
                matched = _roles_matched(resources, roles) if roles else len(resources) == 1
                valid = (matched and len(resources) == len(set(operation.resource_ids))
                         and all(r.capabilities.issuperset(spec.required_capabilities) for r in resources)
                         and processing_seconds(graph, operation, spec) > 0)
                yield _check("resource_qualified", valid, operation_instance_id=operation_id)
        else:
            per_unit = visits is not None or split_order(graph, order_id)
            yield _check("operation_coverage", instance_fields(operation) == instance_fields(spec)
                         and (not per_unit or type(operation.quantity) is int and operation.quantity == 1),
                         operation_instance_id=operation_id)
            yield from _operation_checks(z3, operation, spec, graph, latest, (start, end), limit, origin, earliest, plan)
        if due is not None and not plan.allow_tardiness:
            yield _check("deadline", end <= due, due_at=order.due_at, due_s=due,
                         order_id=order_id, operation_id=operation_id)
        if visits is None:
            yield from _transfer_checks(z3, process, graph, scheduled, spec, order_id, completed, fixed)


def _plan_checks(z3, plan, graph, solver, limit, materials):
    visits = job_visits(graph) if assembly_mode(graph) else None
    scope = {op.order_id for op in plan.operations}
    expected = {oid for oid in plan.order_ids if oid not in graph.orders or
                (visits.get(oid) if visits is not None else graph.processes[graph.orders[oid].process_key].operations)}
    checks = [_check("plan_scope", plan.plant_namespace == graph.plant_namespace
                     and (not plan.order_ids or scope == expected))]
    operations, assignments, windows = defaultdict(dict), defaultdict(list), {}
    latest = latest_telemetry(graph.telemetry)
    origin, earliest = job_clock(graph, plan.shift_start, plan.plant_timezone, plan.as_of)
    if plan.strategy_id:
        checks.append(_check("plan_scope", bool(plan.order_ids) and bool(plan.shift_started_at)
                             and type(plan.horizon_s) is int and plan.horizon_s > 0))
    if graph.planning.shift_started_at:
        checks.append(_check("plan_scope", plan.plant_timezone == graph.planning.plant_timezone))
    if plan.shift_started_at:
        checks.append(_check("timing", datetime.fromisoformat(plan.shift_started_at) == origin and plan.horizon_s > 0
                             and (not graph.planning.horizon_s or plan.horizon_s <= graph.planning.horizon_s)))
    locked = locked_jobs(graph, scope, origin, plan.as_of)
    for index, op in enumerate(plan.operations):
        start, end = z3.Ints(f"start_{index} end_{index}")
        key = instance_key(op)
        a, b = operation_seconds(op)
        if (type(a) is not int or type(b) is not int or visits is not None and op.start_s is None
                or (op.start_s is None) != (op.end_s is None)):
            return [*checks, _check("timing", False, operation=key)]
        # Bind the actual dispatch instants and independently compare the IR seconds.
        # A forged ISO timestamp must also expose overlaps in the downstream schedule.
        try:
            actual = shift_second(op.starts_at, origin), shift_second(op.ends_at, origin)
        except (OverflowError, TypeError, ValueError):
            actual = a, b
        solver.add(start == actual[0], end == actual[1])
        checks.append(_check("operation_coverage", key not in windows, order_id=op.order_id, operation_id=op.operation_id))
        windows[key] = actual
        operations[op.order_id][op.operation_instance_id] = (op, start, end)
        for rid in set(op.resource_ids):
            assignments[rid].append((key, start, end))
    late, total = {}, 0
    for oid, scheduled in operations.items():
        checks.extend(_order_checks(z3, oid, scheduled, locked, graph, latest, limit, origin, earliest, plan, visits))
        if plan.allow_tardiness and oid in graph.orders:
            due = effective_due_seconds(graph.orders[oid], origin, plan.plant_timezone)
            finish = max(windows[oid, op][1] for op in scheduled)
            late[oid] = max(0, finish - due) if due is not None else 0
            weight = graph.orders[oid].tardiness_weight
            checks.append(_check("tardiness", type(weight) is int and weight > 0, order_id=oid))
            total += late[oid] * weight
    consistent = (late == plan.tardiness_s and total == plan.total_tardiness_s and type(plan.total_tardiness_s) is int
                  and all(type(value) is int for value in plan.tardiness_s.values()))
    checks.append(_check("tardiness", consistent, expected=late))
    checks.extend(_check("held_station_capacity", valid, **details) for valid, details in
                  held_station_checks(z3, graph, plan, windows, assignments, origin))
    checks.extend(_capacity_checks(z3, graph, windows, assignments, origin, plan))
    checks.extend(_check("shift_quota", valid, **fields) for valid, fields in quota_checks(graph, plan, windows, origin))
    checks.extend(_Check(valid, details) for valid, details in
                  discrete_checks(z3, graph, plan, operations, locked, origin, earliest, _roles_matched))
    missing = locked.keys() - windows.keys()
    checks.append(_check("execution_progress", not missing, missing=sorted(missing)))
    checks.extend(_Check(valid, detail) for valid, detail in
                  inventory_checks(z3, graph, plan, windows, origin, earliest, materials, visits))
    if visits is not None:
        checks.extend(_Check(valid, details) for valid, details in candidate_checks(z3, graph, plan))
    return checks


def _certificate(plan, graph, status, *, source="", counterexample=None, standby=(), materials=None, machine=None):
    digest = plan_digest(plan)
    st_digest = sha256(source.encode("utf-8")).hexdigest() if source else ""
    orders = {op.order_id: graph.orders[op.order_id] for op in plan.operations if op.order_id in graph.orders}
    process_ids = {order.process_id for order in orders.values()}
    process_inputs = {pid: graph.processes.get(pid) for pid in process_ids}
    model = machine or (st_proof_model() if source else {})
    change_digest = sha256_hex((digest, orders, process_inputs, graph.planning, st_digest, model))
    return VerificationCertificate(
        "cert-" + sha256_hex((change_digest, status)), plan.plan_id, digest, change_digest,
        verified=status == "UNSAT", smt_status=status,
        checked_invariants=_INVARIANTS + (("st_interlocks",) if source else ()) + (("standby_stopped",) if standby else ()),
        strategy_id=plan.strategy_id, covered_constraints=plan.covered_constraints, as_of=plan.as_of,
        materials=materials or {}, violations=tuple((counterexample or {}).get("violations", ())),
        counterexample=counterexample, structured_text=source, st_sha256=st_digest,
        st_interlocks_proved=bool(source) and status == "UNSAT", standby_resources=standby, st_proof_model=model,
    )


def verify_job(
    z3, plan: CandidatePlan, graph: SemanticGraph, *, max_spindle_temp_c: float = 78.0,
    include_plc_codegen: bool = False, generate=generate_structured_text, machine_profile=None,
) -> VerificationCertificate:
    if not plan.feasible or not plan.operations:
        return _certificate(plan, graph, "INFEASIBLE")
    solver, materials = z3.Solver(), {}
    try:
        inputs = graph if assembly_mode(graph) else job_graph(graph, proposed_units(graph, plan))
        checks = _plan_checks(z3, plan, inputs, solver, max_spindle_temp_c, materials)
    except (OverflowError, TypeError, ValueError, KeyError, AttributeError, IndexError, StopIteration) as exc:
        checks = [_check("execution_progress", False, reason=str(exc))]
    checks = [_Check(z3.BoolVal(c.valid), c.details) if isinstance(c.valid, bool) else c for c in checks]
    solver.add(z3.Or(*(z3.Not(check.valid) for check in checks)))
    result = solver.check()
    if result == z3.sat:
        model = solver.model()
        violations = [check.details for check in checks if z3.is_false(model.eval(check.valid, model_completion=True))]
        return _certificate(plan, graph, "SAT", materials=materials,
                            counterexample={**violations[0], "violations": violations})
    if result != z3.unsat:
        return _certificate(plan, graph, "UNKNOWN", counterexample={"reason": solver.reason_unknown()})
    source = ""
    standby = ()
    if include_plc_codegen:
        resources = plc_resources(plan, graph)
        assigned = {rid for op in control_operations(plan, graph) for rid in op.resource_ids}
        standby = tuple(rid for rid in resources if rid not in assigned)
        if not resources:
            return _certificate(plan, graph, "PLC_UNAVAILABLE", counterexample={"reason": "No equipment assigned"})
        conflict = (active_control_conflict(graph, assigned.intersection(resources), max_spindle_temp_c)
                    or standby_conflict(plan, graph, standby, max_spindle_temp_c))
        if conflict is not None:
            return _certificate(plan, graph, "SAT", counterexample={**conflict, "violations": [conflict]})
        if machine_profile is not None:
            from ._machine_certificate import machine_certificate
            return machine_certificate(z3, _certificate, plan, graph, resources, standby, max_spindle_temp_c,
                                       materials, machine_profile)
        for resource_id in resources:
            program, _ = generate(plan, graph, resource_id)
            safe, witness = prove_st_interlocks(program, require_stopped=resource_id in standby)
            source += program
            if not safe:
                return _certificate(plan, graph, "ST_UNSAFE", source=source,
                                    counterexample={"resource_id": resource_id, **(witness or {})})
    return _certificate(plan, graph, "UNSAT", source=source, standby=standby, materials=materials)
