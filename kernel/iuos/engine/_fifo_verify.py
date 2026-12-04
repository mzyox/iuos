"""Rebuild single-lane FIFO arrivals and withdrawals from dispatch and fixed work."""

from collections import defaultdict
from itertools import groupby

from iuos.domain.instances import instance_key, order_reference
from iuos.domain.constraint_inputs import discrete_fifo_buffers

from ._execution_windows import locked_window, rolling_window, shift_second


def _endpoint_seconds(key, endpoint_ids, scheduled, bookings, executions, origin, as_of):
    proposed = scheduled.get(key)
    reservations, actuals = bookings.get(key, ()), executions.get(key, ())
    if len(reservations) > 1 or len(actuals) > 1:
        raise ValueError(f"Ambiguous FIFO endpoint records for {key}")
    booking = next(iter(reservations), None)
    if proposed:
        resources, window = proposed
    elif actuals:
        actual = actuals[0]
        if actual.resource_id not in endpoint_ids or (booking and actual.resource_id not in booking.resource_ids):
            raise ValueError(f"FIFO endpoint differs from the MES assignment for {key}")
        times = rolling_window(actual, as_of, booking) if as_of is not None else locked_window(actual, booking)
        resources = booking.resource_ids if booking else (actual.resource_id,)
        window = tuple(shift_second(t.isoformat(), origin) for t in times)
    elif booking:
        resources = booking.resource_ids
        window = shift_second(booking.starts_at, origin), shift_second(booking.ends_at, origin)
    else:
        return None
    if len(set(resources).intersection(endpoint_ids)) != 1 or window[0] >= window[1]:
        raise ValueError(f"Missing or ambiguous FIFO station assignment or window for {key}")
    return window


def _stays(graph, plan, windows, origin, buffer, descriptor):
    visits = {u["order_id"] for u in graph.units if u["unit_kind"] == "primary" and
              buffer.upstream in u["route"] and buffer.downstream in u["route"]}
    scheduled = {instance_key(op): (op.resource_ids, windows[instance_key(op)])
                 for op in plan.operations}
    bookings, executions = defaultdict(list), defaultdict(list)
    for row in graph.schedules.values():
        bookings[instance_key(row)].append(row)
    for row in (*graph.executions.values(), *graph.shared_executions):
        if row.assignment_locked():
            executions[instance_key(row)].append(row)
    for oid, stage in bookings.keys() | executions.keys() | scheduled.keys():
        if (oid, stage) in (order_reference(graph, oid, buffer.upstream), order_reference(graph, oid, buffer.downstream)) and oid not in visits:
            raise ValueError(f"FIFO endpoint for {oid} has no matching single-unit traversal")
    stays = []
    for oid in sorted(visits):
        before = _endpoint_seconds(order_reference(graph, oid, buffer.upstream), descriptor["upstream_ids"], scheduled,
                                   bookings, executions, origin, plan.as_of)
        after = _endpoint_seconds(order_reference(graph, oid, buffer.downstream), descriptor["downstream_ids"], scheduled,
                                  bookings, executions, origin, plan.as_of)
        if before is None and after is None:
            continue
        if before is None or after is None:
            raise ValueError(f"Incomplete fixed FIFO traversal for {oid}")
        stays.append((before[1], after[0], oid))
    return stays


def _check_lane(buffer, stays):
    events = defaultdict(int)
    for entry, exit_s, oid in stays:
        if exit_s < entry + buffer.min_lag_s:
            yield dict(reason="FIFO withdrawal precedes the minimum lag", order_id=oid, entry_s=entry, exit_s=exit_s)
        events[entry] += 1
        events[exit_s] -= 1
    level = 0
    for second in sorted(events):
        level += events[second]
        if level > buffer.capacity:
            yield dict(reason="FIFO capacity exceeded", time_s=second, occupancy=level)

    previous = None
    for entry, group in groupby(sorted(stays), key=lambda stay: stay[0]):
        batch = tuple(group)
        first, last = batch[0], batch[-1]
        if first[1] != last[1]:
            yield dict(reason="Ambiguous queue order for simultaneous FIFO arrivals", entry_s=entry,
                       order_ids=(first[2], last[2]), exit_s=(first[1], last[1]))
        if previous and previous[1] > first[1]:
            yield dict(reason="FIFO departure overtakes an earlier arrival", order_ids=(previous[2], first[2]),
                       entry_s=(previous[0], first[0]), exit_s=(previous[1], first[1]))
        previous = last


def fifo_violations(graph, plan, windows, origin):
    """A shared second allows ordered withdrawals; unequal exits need an unambiguous arrival order."""
    descriptors = {row["buffer_id"]: row for row in graph.buffers}
    for buffer in discrete_fifo_buffers(graph):
        try:
            stays = _stays(graph, plan, windows, origin, buffer, descriptors[buffer.buffer_id])
            for details in _check_lane(buffer, stays):
                yield "buffer_fifo_order", {"buffer_id": buffer.buffer_id, **details}
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            yield "buffer_fifo_order", dict(buffer_id=buffer.buffer_id, reason=str(exc))
