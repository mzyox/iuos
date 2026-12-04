"""Count units processed on each quota-limited resource over the complete shift."""

from collections import Counter

from iuos.domain.instances import instance_key
from iuos.domain.occupancy import allocations_by_operation

from ._allocations import reservation_windows


def external_usage(graph, planned, origin, as_of, *, flow=False):
    """Retained APS bookings consume quota. The corresponding MES actual supersedes one booking."""
    quotas = {rid: r.shift_quota for rid, r in graph.resources.items() if r.shift_quota is not None}
    usage = Counter()
    if not quotas:
        return usage
    booked = allocations_by_operation(graph.schedules)
    actuals = {instance_key(row): row for row in (*graph.executions.values(), *graph.shared_executions)
               if row.assignment_locked()}
    horizon = graph.planning.horizon_s
    for row, start, end in reservation_windows(graph, planned, origin, graph.planning.plant_timezone,
                                               replace_shift=flow, as_of=as_of):
        key = instance_key(row)
        if key in actuals and booked.get(key) is row:
            continue
        if end is not None and end <= 0 or horizon and start is not None and start >= horizon:
            continue
        actual = actuals.get(key) if row.allocation_id.startswith("MES/") else None
        quantity = actual.completed_quantity if actual and actual.state == "completed" else row.quantity
        if quantity is None and actual and key in booked:
            quantity = booked[key].quantity
        if quantity is None:
            order = graph.orders.get(row.order_id)
            quantity = 1 if row.unit_id else order.quantity if order else None
        for rid in quotas.keys() & set(row.resource_ids):
            usage[rid] += quantity if quantity is not None else quotas[rid]
    return usage


def job_quota_constraints(schedule):
    graph, plan = schedule.graph, schedule.plan
    usage = external_usage(graph, schedule.tasks, schedule.shift, plan.as_of)
    for rid, resource in graph.resources.items():
        if resource.shift_quota is None:
            continue
        total = usage[rid]
        for task in schedule.tasks.values():
            count = 1 if task.spec.unit_id else graph.orders[task.order_id].quantity
            if task.locked and task.locked.end_s > 0 and rid in task.locked.resource_ids:
                total += count
            elif rid in task.choices:
                total += count * task.choices[rid]
        active = schedule.assume("shift_quota", rid, shift_quota=resource.shift_quota)
        schedule.model.add(total <= resource.shift_quota).only_enforce_if(active)


def quota_checks(graph, plan, windows, origin, *, flow=False):
    usage = external_usage(graph, windows, origin, plan.as_of, flow=flow)
    for row in plan.operations:
        if windows[instance_key(row)][1] <= 0:
            continue
        order = graph.orders.get(row.order_id)
        count = 1 if row.unit_id else order.quantity if order else 0
        for rid in set(row.resource_ids):
            usage[rid] += count
    for rid, resource in graph.resources.items():
        if resource.shift_quota is not None:
            yield usage[rid] <= resource.shift_quota, dict(resource_id=rid, count=usage[rid],
                                                           shift_quota=resource.shift_quota)
