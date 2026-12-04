"""Require unambiguous APS and MES evidence on the opted-in discrete batch model."""

from collections import defaultdict
from datetime import datetime

from .instances import instance_key


def assignment_matches(graph, resources, spec):
    """A simultaneous assignment supplies one distinct, qualified resource per role."""
    if not resources or len(resources) != len(set(resources)):
        return False
    if any(rid not in graph.resources or not graph.resources[rid].capabilities.issuperset(spec.required_capabilities)
           for rid in resources):
        return False
    roles = set(spec.required_roles)
    if not roles:
        return len(resources) == 1
    matched = {}

    def assign(role, tried):
        for rid in resources:
            if rid in tried or not graph.resources[rid].matches_role(role):
                continue
            tried.add(rid)
            if rid not in matched or assign(matched[rid], tried):
                matched[rid] = role
                return True
        return False

    return len(roles) == len(resources) and all(assign(role, set()) for role in sorted(roles))


def _bound(graph, row, spec, owners):
    if not spec or (row.operation_id, row.visit_index, row.route_version) != (
            spec.operation_id, spec.visit_index, spec.route_version):
        return False
    if row.unit_id and (owners.get(row.unit_id) != row.order_id or graph.orders[row.order_id].quantity != 1):
        return False
    return not spec.unit_id or row.unit_id == spec.unit_id


def _valid_facts(row, booking):
    if row.state == "scheduled":
        return not (row.completed_quantity or row.actual_starts_at or row.actual_ends_at)
    if not row.actual_starts_at:
        return False
    if row.state == "completed":
        return bool(row.actual_ends_at and datetime.fromisoformat(row.actual_starts_at) < datetime.fromisoformat(row.actual_ends_at))
    if row.state != "running" or row.completed_quantity or row.actual_ends_at:
        return False
    start = row.starts_at or (booking.starts_at if booking else "")
    end = row.ends_at or (booking.ends_at if booking else "")
    return bool(start and end and datetime.fromisoformat(start) < datetime.fromisoformat(end))


def record_issues(graph):
    issues = defaultdict(set)
    visits = {(oid, op.operation_instance_id): op for oid, order in graph.orders.items()
              for op in graph.processes[order.process_key].operations}
    owners = {u["unit_id"]: u["order_id"] for u in graph.units}
    bookings, records = {}, set()
    for row in graph.schedules.values():
        key = instance_key(row)
        spec = visits.get(key)
        if (key in bookings or not _bound(graph, row, spec, owners)
                or row.quantity not in (None, graph.orders[row.order_id].quantity)):
            issues["ambiguous_operation_instance"].add(row.allocation_id)
        elif not assignment_matches(graph, row.resource_ids, spec):
            issues["resource_assignment"].add(row.allocation_id)
        bookings[key] = row
    for row in graph.executions.values():
        key = instance_key(row)
        spec, booking = visits.get(key), bookings.get(key)
        if key in records or not _bound(graph, row, spec, owners):
            issues["ambiguous_operation_instance"].add(row.execution_id)
            continue
        records.add(key)
        if not _valid_facts(row, booking):
            issues["execution_locks"].add(row.execution_id)
        if not row.assignment_locked():
            continue
        assignment = booking.resource_ids if booking else (row.resource_id,)
        if row.resource_id not in assignment or not assignment_matches(graph, assignment, spec):
            issues["resource_assignment"].add(row.execution_id)
        cycles = spec.parameters.get("resource_cycle_s")
        if cycles and row.resource_id not in cycles:
            issues["resource_cycle_s"].add(row.execution_id)
    return {kind: tuple(sorted(ids)) for kind, ids in issues.items()}
