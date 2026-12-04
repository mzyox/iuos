"""Explain changes to a frozen operation using its original allocation and the current plant cut."""

from iuos.domain.assembly import assembly_mode
from iuos.domain.flow_instances import flow_key, flow_task_index
from iuos.domain.instances import instance_key, instance_reference
from iuos.domain.telemetry import latest_telemetry, telemetry_rejection
from iuos.domain.unit_isolation import held_slots, isolation_rows
from ._allocations import reservation_windows
from ._job_progress import job_reservations
from ._schedule_time import interval_window, operation_seconds


def _resource_evidence(anchor, graph, ctx):
    held = held_slots(graph, "station")
    for rid in anchor.resource_ids:
        resource = graph.resources.get(rid)
        if resource is None:
            yield dict(reason="resource_missing", resource_id=rid)
            continue
        if not resource.is_available():
            yield dict(reason="resource_unavailable", resource_id=rid, state=str(resource.state))
        elif issue := telemetry_rejection(resource, latest_telemetry(graph.telemetry).get(rid)):
            yield dict(reason="resource_telemetry", resource_id=rid, diagnostic=issue)
        for window in resource.unavailable_windows:
            start, end = interval_window(*window, ctx.origin, ctx.zone)
            if start < end and anchor.start_s < end and start < anchor.end_s:
                yield dict(reason="unavailable_window", resource_id=rid, starts_at=window[0], ends_at=window[1])
        if len(held.get(rid, ())) >= resource.capacity:
            yield dict(reason="held_station_capacity", resource_id=rid, held_units=held[rid])


def _predecessors(key, graph):
    order = graph.orders.get(key[0])
    process = graph.processes.get(order.process_key) if order else None
    for spec in process.operations if process else ():
        if spec.operation_instance_id == key[1]:
            for ref in spec.predecessor_ids:
                yield (key[0], instance_reference(process.operations, ref)), spec.min_lag_s
    flow = graph.planning.flow
    if flow:
        scene = flow.to_model()
        for unit in scene["units"]:
            if unit["order"] != key[0]:
                continue
            for index, stage in enumerate(unit["route"][1:], 1):
                if flow_key(unit, stage, index=index) == key:
                    before = unit["route"][index - 1]
                    lag = max((b["min_lag_s"] for b in scene["buffers"].values()
                               if (b["upstream"], b["downstream"]) == (before, stage)), default=0)
                    yield flow_key(unit, before, index=index-1), lag


def _time_evidence(key, anchor, op, actual, graph):
    locked = {instance_key(r): r for r in graph.executions.values() if r.assignment_locked()}
    if key in locked:
        yield dict(reason="execution_lock", execution_id=locked[key].execution_id)
    for pred, lag in _predecessors(key, graph):
        if pred not in actual or operation_seconds(actual[pred])[1] + lag <= anchor.start_s:
            continue
        evidence = dict(predecessor_instance_id=pred[1], predecessor_end_s=operation_seconds(actual[pred])[1],
                        min_lag_s=lag)
        if pred in locked:
            yield dict(reason="upstream_actual_delay", execution_id=locked[pred].execution_id, **evidence)
        else:
            yield dict(reason="precedence", **evidence)
    if op is None:
        owner = next((u for u in isolation_rows(graph) if u["unit_id"] == anchor.unit_id), None)
        if owner and owner["status"] in ("hold", "scrapped"):
            yield dict(reason="unit_" + owner["status"], unit_id=anchor.unit_id)
        else:
            yield dict(reason="operation_not_scheduled")


def _external(graph, actual, plan, ctx):
    if graph.planning.flow and not assembly_mode(graph):
        planned = set(actual) | set(flow_task_index(graph.planning.flow.to_model()["units"]))
        return reservation_windows(graph, planned, ctx.origin, replace_shift=True, as_of=plan.as_of)
    return job_reservations(graph, actual, ctx.origin, plan)


def _overlaps(key, anchor, actual, graph, plan, ctx):
    external = tuple(_external(graph, actual, plan, ctx))
    for rid in anchor.resource_ids:
        resource = graph.resources.get(rid)
        if resource is None:
            continue
        windows = [(instance, None, *operation_seconds(op)) for instance, op in actual.items()
                   if key != instance and rid in op.resource_ids and operation_seconds(op)[0] < anchor.end_s
                   and anchor.start_s < operation_seconds(op)[1]]
        windows.extend((instance_key(row), row.allocation_id, a, b) for row, a, b in external
                       if rid in row.resource_ids and a is not None and b is not None and a < anchor.end_s and anchor.start_s < b)
        for point in sorted({anchor.start_s, *(max(a, anchor.start_s) for _, _, a, _ in windows)}):
            busy = [(k, ident) for k, ident, a, b in windows if a <= point < b]
            if len(busy) >= resource.capacity:
                yield dict(reason="resource_occupied", resource_id=rid, time_s=point,
                           occupying_instances=tuple(sorted(k for k, _ in busy)),
                           existing_allocations=tuple(sorted(ident for _, ident in busy if ident is not None)))
                break


def _late_lots(key, anchor, plan, graph):
    supplies = {s.id: s for s in graph.planning.time_phased_materials.supplies}
    for row in plan.material_lot_allocations:
        if (row["order_id"], row["operation_instance_id"]) == key and (lot := supplies.get(row["supply_id"])):
            consume = anchor.start_s if row["consume_at"] == "start" else anchor.end_s
            if lot.available_s > consume:
                yield dict(reason="material_availability", supply_id=lot.id, available_s=lot.available_s,
                           baseline_consume_s=consume, demand_id=row["demand_id"])


def violation_detail(key, anchor, op, actual, graph, ctx, plan):
    evidence = (*_resource_evidence(anchor, graph, ctx), *_time_evidence(key, anchor, op, actual, graph))
    if not evidence:
        evidence = (*_late_lots(key, anchor, plan, graph), *_overlaps(key, anchor, actual, graph, plan, ctx))
    if not evidence:
        # Several optimal subsets may exist. The proven bound explains the trade without
        # attributing it to a particular machine, operator, or execution without evidence.
        evidence = (dict(reason="joint_schedule_constraints", minimum_breaks=plan.frozen_violations_count,
                         infeasible_break_budget=plan.frozen_violations_count - 1),)
    return dict(order_id=key[0], operation_instance_id=key[1], reason=evidence[0]["reason"], evidence=evidence,
                baseline_resource_ids=anchor.resource_ids, baseline_resource_ranks=anchor.resource_ranks,
                baseline_start_s=anchor.start_s, baseline_end_s=anchor.end_s,
                actual_start_s=operation_seconds(op)[0] if op else None, actual_resource_ids=tuple(sorted(op.resource_ids)) if op else ())
