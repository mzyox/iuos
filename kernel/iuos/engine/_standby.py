"""Check idle standby equipment before approving a partial control project."""

from iuos.domain import OperationalState
from iuos.domain.instances import instance_key
from iuos.domain.telemetry import observed_resource

from ._job_progress import job_reservations
from ._schedule_time import job_clock, operation_seconds
from .graph_sync import exceeds_temperature, latest_telemetry


def active_control_conflict(graph, resources, limit):
    latest = latest_telemetry(graph.telemetry)
    for rid in sorted(resources):
        resource = graph.resources[rid]
        observed = observed_resource(resource, latest.get(rid), limit)
        if not observed.is_available() or exceeds_temperature(observed.metrics.get("spindle_temp_c"), limit):
            return {"invariant": "resource_available", "resource_id": rid,
                    "reason": "An unfinished control operation requires a healthy resource"}
    return None


def standby_conflict(plan, graph, standby, limit):
    if not standby:
        return None
    latest = latest_telemetry(graph.telemetry)
    try:
        origin, now = job_clock(graph, plan.shift_start, plan.plant_timezone, plan.as_of)
    except (OverflowError, TypeError, ValueError):
        return {"invariant": "standby_stopped", "reason": "invalid plan calendar for standby check"}
    plan_start = min(now, *(operation_seconds(op)[0] for op in plan.operations))
    plan_end = max(operation_seconds(op)[1] for op in plan.operations)
    for rid in standby:
        sample = latest.get(rid)
        resource = graph.resources.get(rid)
        hot = sample is not None and exceeds_temperature(sample.measurements.get("spindle_temp_c"), limit)
        if not hot and ((sample is not None and sample.state == OperationalState.RUNNING)
                        or (resource is not None and resource.state == OperationalState.RUNNING)):
            return {"invariant": "standby_stopped", "resource_id": rid,
                    "reason": f"standby resource {rid} is currently running"}
    planned = (instance_key(op) for op in plan.operations)
    standby_set = set(standby)
    for allocation, ext_start, ext_end in job_reservations(graph, planned, origin, plan):
        shared = sorted(standby_set.intersection(allocation.resource_ids))
        if not shared:
            continue
        if ext_start is None or ext_end is None or ext_end < ext_start:
            return {"invariant": "standby_stopped", "resource_id": shared[0],
                    "existing_allocation_id": allocation.allocation_id,
                    "reason": "standby resource has an invalid schedule window"}
        if ext_end > plan_start and ext_start < plan_end:
            return {"invariant": "standby_stopped", "resource_id": shared[0], "order_id": allocation.order_id,
                    "existing_allocation_id": allocation.allocation_id,
                    "reason": f"standby resource {shared[0]} has an active or overlapping schedule"}
    return None
