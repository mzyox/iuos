"""Exact, immutable job-shop execution windows and causal constraints."""

from math import ceil

from iuos.domain import ScheduledOperation
from iuos.domain.instances import instance_fields, instance_key

from ._allocations import allocations_by_operation, reservation_windows
from ._execution_windows import locked_window, rolling_window, shift_second


def locked_jobs(graph, orders, shift, as_of=None):
    reserved = allocations_by_operation(graph.schedules)
    result = {}
    for row in graph.executions.values():
        if row.order_id not in orders or not row.assignment_locked():
            continue
        key = instance_key(row)
        allocation = reserved.get(key)
        if allocation and (allocation.operation_id != row.operation_id or allocation.visit_index != row.visit_index or
                           (allocation.unit_id and row.unit_id and allocation.unit_id != row.unit_id) or
                           (allocation.route_version and allocation.route_version != row.route_version)):
            raise ValueError(f"Inconsistent locked operation instance {key}")
        start, end = (rolling_window(row, as_of, allocation) if as_of is not None
                      else locked_window(row, allocation))
        begin, finish = (shift_second(t.isoformat(), shift) for t in (start, end))
        resources = allocation.resource_ids if allocation else (row.resource_id,)
        if key in result or not row.resource_id or row.resource_id not in resources:
            raise ValueError(f"已开工工序的资源分配不一致：{row.execution_id}")
        result[key] = ScheduledOperation(
            row.order_id, row.operation_id, resources, start.isoformat(), end.isoformat(), begin // 60, ceil(finish / 60),
            ceil((finish - begin) / 60), duration_s=finish - begin, start_s=begin, end_s=finish, **instance_fields(row),
        )
    return result


def completed_keys(graph):
    return {instance_key(row) for row in graph.executions.values() if row.state == "completed"}


def job_reservations(graph, keys, origin, plan):
    """An external MES actual replaces its corresponding APS booking, including on pooled resources."""
    booked = allocations_by_operation(graph.schedules)
    external = {instance_key(row) for row in (*graph.executions.values(), *graph.shared_executions)
                if row.assignment_locked()}
    for booking, start, end in reservation_windows(graph, keys, origin, plan.plant_timezone, as_of=plan.as_of):
        key = instance_key(booking)
        if key in external and booking is booked.get(key):
            continue
        yield booking, start, end
