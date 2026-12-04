"""Bind shared resource occupancy to the versioned execution projection."""

from collections import defaultdict

from .canonical import sha256_hex
from .instances import instance_key


def allocations_by_operation(schedules):
    # When an operation has split allocations, update one stable row. The others stay booked.
    rows = sorted(schedules.values(), key=lambda row: row.allocation_id)
    return {instance_key(row): row for row in rows}


def scope_executions(rows, orders, resources, schedules):
    """Keep the order projection scoped and bind all locked occupants of each shared resource."""
    selected, shared, by_resource = {}, [], defaultdict(dict)
    bookings = allocations_by_operation(schedules)
    for row in rows:
        in_scope = orders is None or row.order_id in orders
        if in_scope:
            selected[row.execution_id] = row
        if not row.assignment_locked():
            continue
        allocation = bookings.get(instance_key(row))
        occupied = {row.resource_id, *(allocation.resource_ids if allocation else ())} & resources.keys()
        for resource in occupied:
            by_resource[resource][row.execution_id] = row
        if occupied and not in_scope:
            shared.append(row)
    return selected, tuple(shared), {f"occupancy:{rid}": sha256_hex(rows) for rid, rows in by_resource.items()}
