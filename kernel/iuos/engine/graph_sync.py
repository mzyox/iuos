"""Read authoritative plant state and diagnose cross-domain inconsistencies."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
import json
import re

from iuos.domain import sha256_hex, IrDialect, SemanticEntity, SemanticGraph, canonical_json
from iuos.domain.telemetry import exceeds_temperature, is_stale_telemetry, latest_telemetry, observed_resource, telemetry_rejection
from iuos.ports import AdapterBundle
from iuos.domain.plant_time import plant_zone, shift_origin
from ._allocations import scope_executions
from ._schedule_time import effective_due_seconds


def resource_rejection(resource, operation):
    if not resource.is_available():
        return f"unavailable ({resource.state}, capacity {resource.capacity})"
    if operation.required_roles and not any(resource.matches_role(role) for role in operation.required_roles):
        return f"role {resource.role} is outside the required roles"
    missing = operation.required_capabilities - resource.capabilities
    if missing:
        return "missing capabilities: " + ", ".join(sorted(missing))
    return None


def _entities(groups):
    entities = {}
    for dialect, kind, records, id_field in groups:
        for item in records:
            entity_id = f"{kind}:{getattr(item, id_field)}"
            entities[entity_id] = SemanticEntity(entity_id, dialect, kind, json.loads(canonical_json(item)))
    return entities


def _batch(port, name, ids, read):
    if snapshot := getattr(port, "read_snapshot", None):
        rows, tokens = snapshot(ids)
    else:
        tokens = port.read_versions(ids)
        rows = read()
        if tokens != port.read_versions(ids):
            raise ValueError(f"{name} changed during snapshot")
    if set(ids) != set(tokens):
        raise ValueError(f"Incomplete {name} version set")
    return rows, {f"{name}:{key}": value for key, value in tokens.items()}


def _read_ports(adapters, orders, resource_ids):
    """Overlap independent native reads. Each adapter retains its own revision checks."""
    ids = tuple(sorted(orders))
    process_ids = tuple(sorted({order.process_id for order in orders.values()}))
    with ThreadPoolExecutor(max_workers=4) as pool:
        schedule = pool.submit(_batch, adapters.schedule, "schedule", ids, adapters.schedule.read_allocations)
        execution = pool.submit(_batch, adapters.execution, "execution", ids, adapters.execution.read_executions)
        control = pool.submit(adapters.control.read_control, resource_ids) if adapters.control else None
        process = pool.submit(adapters.process.read_processes, process_ids)
        resources = {item.resource_id: item for item in adapters.schedule.read_resources(resource_ids)}
        bookings, aps = schedule.result()
        jobs, mes = execution.result()
        controllers = {item.resource_id: item for item in control.result()} if control else {}
        processes = {item.process_id: item for item in process.result()}
    return processes, resources, bookings, jobs, controllers, {**aps, **mes}


def _planning_inputs(graph, adapters, shift_start, plant_timezone, shift_started_at, jobs):
    if not shift_start and not shift_started_at and not adapters.inventory:
        return graph
    if shift_started_at:
        origin = datetime.fromisoformat(shift_started_at)
        if origin.utcoffset() is None or origin.microsecond:
            raise ValueError("Expected a timezone-aware shift origin at whole seconds")
        origin = origin.astimezone(UTC)
    else:
        origin = shift_origin(datetime.fromisoformat(graph.synced_at), shift_start or "08:00", plant_timezone)
    spec = replace(graph.planning, shift_started_at=origin.astimezone(plant_zone(plant_timezone)).isoformat(),
                   plant_timezone=plant_timezone, wall_clock_bound=not bool(shift_started_at))
    orders = {key: replace(order, due_s=effective_due_seconds(order, origin, plant_timezone))
              for key, order in graph.orders.items()}
    processes = {key: replace(process, operations=tuple(replace(op, duration_s=op.processing_s)
                                                       for op in process.operations))
                 for key, process in graph.processes.items()}
    versions = dict(graph.version_tokens)
    if adapters.inventory:
        materials, tokens = adapters.inventory.read_snapshot(
            orders, processes, {r.execution_id: r for r in jobs}, spec.shift_started_at, plant_timezone)
        if not tokens or not all(key.startswith("inventory:") for key in tokens):
            raise ValueError("Missing inventory revision")
        versions.update(tokens)
        spec = replace(spec, time_phased_materials=materials)
    return replace(graph, planning=spec, orders=orders, processes=processes, version_tokens=versions)


def sync_semantic_graph(
    plant_namespace: str, adapters: AdapterBundle, max_spindle_temp_c: float = 78.0,
    order_ids=None, resource_ids=None, *, shift_start=None, plant_timezone="UTC", shift_started_at=None,
) -> SemanticGraph:
    if snapshot := getattr(adapters.order, "read_snapshot", None):
        rows, revisions = snapshot(order_ids)
    else:
        rows = adapters.order.read_orders(order_ids)
        revisions = {row.order_id: sha256_hex(row) for row in rows}
    orders = {item.order_id: item for item in rows}
    if set(orders) != set(revisions):
        raise ValueError("Incomplete order versions")
    versions = {f"order:{key}": revision for key, revision in revisions.items()}
    processes, resources, bookings, jobs, control, tokens = _read_ports(adapters, orders, resource_ids)
    versions.update(tokens)
    target_orders = set(orders)
    target_resources = set(resources)
    allocations = {
        item.allocation_id: item for item in bookings
        if item.order_id in target_orders or target_resources.intersection(item.resource_ids)
    }
    executions, shared, occupancy = scope_executions(jobs, order_ids, resources, allocations)
    versions.update(occupancy)
    telemetry = tuple(adapters.telemetry.read_telemetry(resource_ids)) if adapters.telemetry else ()
    for key, item in control.items():
        for member in item.project_resources or (key,):
            versions[f"control:{member}"] = item.program_version
    latest = latest_telemetry(telemetry)
    native_states = {key: resource.state for key, resource in resources.items()}
    for key, resource in resources.items():
        if adapters.telemetry is None and adapters.inventory is not None:
            resource = replace(resource, telemetry_required=False)
        resources[key] = observed_resource(resource, latest.get(key), max_spindle_temp_c)
    entities = _entities((
        (IrDialect.PLAN, "order", orders.values(), "order_id"),
        (IrDialect.PLAN, "resource", resources.values(), "resource_id"),
        (IrDialect.PLAN, "allocation", allocations.values(), "allocation_id"),
        (IrDialect.PROCESS, "process", processes.values(), "process_id"),
        (IrDialect.PROCESS, "execution", executions.values(), "execution_id"),
        (IrDialect.CONTROL, "telemetry", latest.values(), "resource_id"),
        (IrDialect.CONTROL, "control", control.values(), "resource_id"),
    ))
    graph = SemanticGraph(plant_namespace, resources, entities, orders, processes, allocations, executions,
                          telemetry, control, version_tokens=versions, shared_executions=shared,
                          native_resource_states=native_states)
    return _planning_inputs(graph, adapters, shift_start, plant_timezone, shift_started_at, jobs)


def process_drift(graph):
    assignments = set()
    drift = []
    for execution in graph.executions.values():
        order = graph.orders.get(execution.order_id)
        process = graph.processes.get(order.process_key) if order else None
        if (not execution.assignment_locked() and process and execution.process_version
                and execution.process_version != process.version):
            drift.append({"order_id": order.order_id, "operation_id": execution.operation_id,
                          "source": "execution", "expected_version": process.version,
                          "observed_version": execution.process_version})
        if execution.resource_id:
            assignments.add((execution.order_id, execution.resource_id))
    for allocation in graph.schedules.values():
        assignments.update((allocation.order_id, rid) for rid in allocation.resource_ids)
    for order_id, resource_id in sorted(assignments):
        order = graph.orders.get(order_id)
        process = graph.processes.get(order.process_key) if order else None
        control = graph.control.get(resource_id)
        observed = control.program_version if control else ""
        # A PLC content digest is an optimistic token. It carries no CAPP version label.
        if process and observed and observed != process.version and not re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", observed, re.I):
            drift.append({"order_id": order_id, "resource_id": resource_id, "source": "control",
                          "expected_version": process.version, "observed_version": observed})
    return drift


def diagnose_graph(graph: SemanticGraph, max_spindle_temp_c: float = 78.0) -> dict:
    faults = []
    gaps = []
    latest = latest_telemetry(graph.telemetry)
    for allocation in graph.schedules.values():
        if graph.orders and allocation.order_id not in graph.orders:
            continue
        for resource_id in allocation.resource_ids:
            resource = graph.resources.get(resource_id)
            if resource is None:
                continue
            temperature = resource.metrics.get("spindle_temp_c")
            hot = exceeds_temperature(temperature, max_spindle_temp_c)
            sample = latest.get(resource_id)
            issue = telemetry_rejection(resource, sample)
            if not resource.is_available() or hot or issue:
                faults.append({"order_id": allocation.order_id, "operation_id": allocation.operation_id,
                               "resource_id": resource_id, "state": resource.state.value,
                               "spindle_temp_c": temperature, "overheated": hot,
                               "alarm_code": sample.measurements.get("alarm_code") if sample else None,
                               "stale": sample is not None and bool(issue), "missing_telemetry": sample is None and bool(issue)})
    for order in graph.orders.values():
        process = graph.processes.get(order.process_key)
        if process is None and graph.planning.flow:
            continue
        if process is None:
            gaps.append({"order_id": order.order_id, "process_id": order.process_id, "reason": "missing process"})
            continue
        for operation in process.operations:
            available = [resource for resource in graph.resources.values()
                         if resource_rejection(resource, operation) is None
                         and not telemetry_rejection(resource, latest.get(resource.resource_id))
                         and not exceeds_temperature(resource.metrics.get("spindle_temp_c"), max_spindle_temp_c)]
            missing = sorted(role for role in set(operation.required_roles)
                             if not any(resource.matches_role(role) for resource in available))
            if missing or not available:
                gaps.append({"order_id": order.order_id, "operation_id": operation.operation_id,
                             "missing_roles": missing, "required_capabilities": sorted(operation.required_capabilities)})
    return {"allocation_faults": faults, "process_version_drift": process_drift(graph), "capability_gaps": gaps}
