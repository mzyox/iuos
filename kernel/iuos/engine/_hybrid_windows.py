"""Necessary visit windows and an advisory forward pass over the fixed FIFO manifest."""

from ._schedule_time import effective_due_seconds, interval_window


def time_windows(schedule):
    graph = schedule.graph
    routes = {}
    for unit in graph.units:
        order = graph.orders[unit["order_id"]]
        operations = graph.processes[order.process_key].operations[1:]
        due = effective_due_seconds(order, schedule.origin, schedule.zone)
        routes[operations[0].operation_instance_id] = (operations, due)
    bounds, paths = {}, {}
    zone, = graph.buffers
    for handoff in schedule.handoffs:
        operations, due = routes[handoff.target_instance_id]
        paths[handoff.target_instance_id] = operations
        latest = min(schedule.limit, due) if due is not None else schedule.limit
        for op in reversed(operations):
            latest -= op.processing_s
            bounds[op.operation_instance_id] = latest
            latest -= op.min_lag_s
        earliest = max(schedule.cut, handoff.available_s + zone["min_lag_s"])
        for index, op in enumerate(operations):
            if index:
                earliest += op.min_lag_s
            key = op.operation_instance_id
            bounds[key] = (earliest, bounds[key])
            earliest += op.processing_s
    return paths, bounds


def calendars(schedule):
    for slot in schedule.graph.topology.slots:
        parent = schedule.graph.resources[slot.resource_id]
        dates = (*parent.unavailable_windows, *slot.unavailable_windows)
        yield slot.slot_id, sorted(interval_window(a, b, schedule.origin, schedule.zone) for a, b in dates)


def next_start(earliest, duration, outages):
    for left, right in outages:
        if earliest + duration <= left:
            break
        if earliest < right:
            earliest = right
    return earliest


def propose(schedule, clocks):
    """Only advisory. Joint constraints retain authority over every time and assignment."""
    free, fifo = {}, schedule.cut
    for edge in schedule.handoffs:
        phase = schedule.phases[schedule.members[edge.source_instance_id].batch_id]
        end = clocks.get(phase["end_s"].index)
        for index, op in enumerate(schedule.paths[edge.target_instance_id]):
            key = op.operation_instance_id
            lo, hi = schedule.bounds[key]
            if not index:
                lo = max(lo, fifo)
            if end is not None:
                lo = max(lo, end + op.min_lag_s)
            choices = schedule.choices[key]
            if not choices:
                return
            at, sid = min((next_start(max(lo, free.get(s, 0)), op.processing_s, schedule.outages[s]), s)
                          for s in choices)
            if at > hi:
                return
            free[sid] = end = at + op.processing_s
            if not index:
                fifo = at
            yield schedule.starts[key], at, choices, sid
