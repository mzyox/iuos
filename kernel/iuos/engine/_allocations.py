"""Identify the existing APS row updated for each planned operation."""

from dataclasses import replace
from datetime import UTC, datetime

from iuos.domain import ScheduleAllocation
from iuos.domain.instances import instance_fields, instance_key, same_instance
from iuos.domain.occupancy import allocations_by_operation, scope_executions
from ._execution_windows import locked_window, rolling_window, shift_second
from ._schedule_time import allocation_window


def reservation_windows(graph, planned, origin, plant_timezone=None, *, replace_shift=False, as_of=None):
    """Yield APS and external MES occupancy in shift seconds or generic calendar minutes."""
    planned = set(planned)
    orders = {order for order, _ in planned}
    bookings = allocations_by_operation(graph.schedules)

    def windows(booking):
        if plant_timezone is None:
            return shift_second(booking.starts_at, origin), shift_second(booking.ends_at, origin)
        return allocation_window(booking, origin, plant_timezone)

    for booking in retained_allocations(graph, planned, replace_shift=replace_shift):
        try:
            start, end = windows(booking)
        except (ValueError, TypeError, OverflowError):
            start, end = None, None
        yield booking, start, end
    for row in (*graph.executions.values(), *graph.shared_executions):
        if row.order_id in orders or not row.assignment_locked():
            continue
        allocation = bookings.get(instance_key(row))
        ids = {row.resource_id, *(allocation.resource_ids if allocation else ())}
        booking = ScheduleAllocation(f"MES/{row.execution_id}", row.order_id, row.operation_id, tuple(sorted(ids)),
                                     "", "", **instance_fields(row))
        try:
            begin, finish = (rolling_window(row, as_of, allocation) if as_of is not None
                             else locked_window(row, allocation))
            start, end = windows(replace(booking, starts_at=begin.isoformat(), ends_at=finish.isoformat()))
        except (ValueError, TypeError, OverflowError):
            start, end = None, None
        yield booking, start, end


def retained_allocations(graph, planned_operations, *, replace_shift=False):
    planned = set(planned_operations)
    orders = {order for order, _ in planned}
    by_operation = allocations_by_operation(graph.schedules)
    replaced = {by_operation[key].allocation_id for key in planned if key in by_operation}
    executing = {instance_key(row) for row in graph.executions.values()}
    locked = {instance_key(row) for row in graph.executions.values() if row.assignment_locked()}
    for row in graph.schedules.values():
        key = instance_key(row)
        if row.allocation_id in replaced:
            continue
        if row.order_id in orders and key not in planned and key not in locked and (replace_shift or key in executing):
            continue
        yield row


def preserves_execution(record, operation, equipment, allocation=None, *, as_of=None):
    """Compare a started unit's assignment and its actual dispatch window by instant."""
    if record.resource_id != equipment or not same_instance(operation, record):
        return False
    try:
        expected = (rolling_window(record, as_of, allocation) if as_of is not None
                    else locked_window(record, allocation))
        dates = tuple(datetime.fromisoformat(value) for value in (operation.starts_at, operation.ends_at))
    except (TypeError, ValueError, OverflowError):
        return False
    return all(date.utcoffset() is not None for date in dates) and tuple(date.astimezone(UTC) for date in dates) == expected
