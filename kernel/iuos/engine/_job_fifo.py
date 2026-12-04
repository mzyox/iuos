"""Order-preserving transfers through an initially empty single FIFO lane."""

from collections import defaultdict
from itertools import combinations

from iuos.domain.instances import instance_key, order_reference
from iuos.domain.constraint_inputs import discrete_fifo_buffers
from ._execution_windows import locked_window, rolling_window, shift_second
from ._strategy import CoverageError


def _unsupported(zone, order):
    return CoverageError("discrete_job_shop", {"buffer_fifo_order": [f"{zone.buffer_id}/{order}"]})


def _fixed_endpoints(graph, tasks, zone, origin, as_of):
    stages = (zone.upstream, zone.downstream)
    bookings, actuals = {}, {}
    for rows, index, field in ((graph.schedules.values(), bookings, "schedule"),
                               ((*graph.executions.values(), *graph.shared_executions), actuals, "actual")):
        for row in rows:
            key = instance_key(row)
            if row.operation_id not in stages or field == "actual" and not row.assignment_locked():
                continue
            if key in index:
                raise _unsupported(zone, row.order_id)
            index[key] = row
    fixed = defaultdict(dict)
    for key in (bookings.keys() | actuals.keys()) - tasks.keys():
        booking, actual = bookings.get(key), actuals.get(key)
        if actual:
            window = rolling_window(actual, as_of, booking) if as_of else locked_window(actual, booking)
            start, end = (date.isoformat() for date in window)
            ids = booking.resource_ids if booking else (actual.resource_id,)
            if actual.resource_id not in ids:
                raise _unsupported(zone, key[0])
        else:
            start, end, ids = booking.starts_at, booking.ends_at, booking.resource_ids
        a, b = shift_second(start, origin), shift_second(end, origin)
        if a >= b:
            raise _unsupported(zone, key[0])
        stage = (actual or booking).operation_id
        if stage in fixed[key[0]]:
            raise _unsupported(zone, key[0])
        fixed[key[0]][stage] = (b if stage == zone.upstream else a), ids, actual.resource_id if actual else None
    return fixed


def _transfers(model, graph, tasks, zone, origin, as_of, assume):
    row = next(r for r in graph.buffers if r["buffer_id"] == zone.buffer_id)
    visits = {}
    stages = {zone.upstream: set(row["upstream_ids"]), zone.downstream: set(row["downstream_ids"])}
    traversals = {u["order_id"] for u in graph.units if zone.upstream in u["route"] and zone.downstream in u["route"]}
    fixed = _fixed_endpoints(graph, tasks, zone, origin, as_of)
    for order, events in fixed.items():
        if order not in traversals or stages.keys() != events.keys() or any(
                len(stages[s].intersection(ids)) != 1 or actual and actual not in stages[s] for s, (_, ids, actual) in events.items()):
            raise _unsupported(zone, order)
        visits[order] = events[zone.upstream][0], events[zone.downstream][0]
    for order in sorted({oid for (oid, _), task in tasks.items() if task.spec.operation_id in stages}):
        for stage, allowed in stages.items():
            task = tasks.get(order_reference(graph, order, stage))
            if task is None or task.locked and len(allowed.intersection(task.locked.resource_ids)) != 1:
                raise _unsupported(zone, order)
            if task.locked is None:
                model.add(sum(used for rid, used in task.choices.items() if rid in allowed) == 1).only_enforce_if(assume)
        visits[order] = tasks[order_reference(graph, order, zone.upstream)].end, tasks[order_reference(graph, order, zone.downstream)].start
    return visits, bool(fixed)


def add_fifo(model, graph, tasks, origin, as_of, assume):
    transfers = {}
    for zone in discrete_fifo_buffers(graph):
        active = assume("buffer_fifo_order", zone.buffer_id)
        visits, has_fixed = _transfers(model, graph, tasks, zone, origin, as_of, active)
        transfers[zone.buffer_id] = visits
        for (first, (a, b)), (second, (c, d)) in combinations(sorted(visits.items()), 2):
            before = model.new_bool_var(f"{zone.buffer_id}/{first}/{second}")
            for left, right in ((a, c), (b, d)):
                model.add(left <= right).only_enforce_if(active, before)
                model.add(left >= right).only_enforce_if(active, ~before)
        if has_fixed:
            stays = []
            for order, (entry, exit_) in visits.items():
                size = model.new_int_var(0, 2**40, f"{zone.buffer_id}/{order}/residence")
                stays.append(model.new_optional_interval_var(entry, size, exit_, active, f"{zone.buffer_id}/{order}"))
                model.add(exit_ >= entry + zone.min_lag_s).only_enforce_if(active)
            model.add_cumulative(stays, [1] * len(stays), zone.capacity)
    return transfers


def check_fifo_entry_ties(transfers, solver):
    # No protocol serial identifies the order of future arrivals at the same instant.
    # Decline an ambiguous witness without declaring the scheduling problem infeasible.
    for buffer_id, visits in transfers.items():
        exits = {}
        for order, (start, end) in visits.items():
            a, b = solver.value(start), solver.value(end)
            if exits.setdefault(a, b) != b:
                raise CoverageError("discrete_job_shop", {"buffer_fifo_order": [f"{buffer_id}/{order}: tied arrivals"]})
