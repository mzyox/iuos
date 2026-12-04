"""Resolve the schedule a rolling plan is anchored to on the current shift clock."""

from dataclasses import dataclass, replace
from datetime import datetime

from iuos.domain import CandidatePlan, ScheduledOperation
from iuos.domain.instances import instance_key
from iuos.domain.occupancy import allocations_by_operation
from ._execution_windows import shift_anchor, shift_second
from ._schedule_time import allocation_window, job_clock, operation_seconds


@dataclass(frozen=True)
class Anchor:
    resource_ids: tuple[str, ...]
    start_s: int
    end_s: int
    resource_ranks: tuple[int, ...]
    unit_id: str
    stage: str


@dataclass(frozen=True)
class FreezeContext:
    horizon_s: int
    has_baseline: bool
    anchors: dict
    origin: datetime
    zone: str
    baseline_plan_id: str | None
    baseline_operations: tuple
    baseline: dict
    weights: tuple
    earliest: int
    scope_all: bool
    comparison_error: str


def stage_for(row, graph):
    flow = graph.planning.flow
    if flow and row.operation_id not in flow.stages:
        for rid in row.resource_ids:
            if rid in flow.lines:
                return flow.lines[rid].stage
        if row.unit_id:
            return row.operation_id.removesuffix("/" + row.unit_id)
    return row.operation_id


def _anchors(rows, graph, orders, origin, zone):
    completed = {instance_key(row) for row in graph.executions.values() if row.state == "completed"}
    pending = {}
    for row in rows:
        key = instance_key(row)
        if (orders is not None and row.order_id not in orders) or key in completed:
            continue
        if key in pending:
            raise ValueError(f"Duplicate baseline operation instance {key}")
        if row.starts_at and row.ends_at:
            start, end = allocation_window(row, origin, zone)
        elif isinstance(row, ScheduledOperation):
            start, end = operation_seconds(row)
        else:
            start, end = allocation_window(row, origin, zone)
        if end <= start or not row.resource_ids or len(set(row.resource_ids)) != len(row.resource_ids):
            raise ValueError(f"Invalid baseline allocation for {key}")
        pending[key] = (start, end, tuple(sorted(row.resource_ids)), row.unit_id, stage_for(row, graph))
    ranks, result = {}, {}
    for key, (start, end, resources, uid, stage) in sorted(pending.items(), key=lambda item: (item[1][0], item[0])):
        positions = tuple(ranks.get(rid, 0) for rid in resources)
        for rid, position in zip(resources, positions):
            ranks[rid] = position + 1
        result[key] = Anchor(resources, start, end, positions, uid, stage)
    return result


def _context(graph, orders, shift_start, zone, as_of, horizon, baseline_id, operations, weights, stable):
    if type(horizon) is not int or horizon < 0:
        raise ValueError("freeze_horizon_s must be a nonnegative integer")
    if graph.planning.flow:
        flow = graph.planning.flow
        origin, zone = shift_anchor(flow), flow.timezone
        earliest = max(0, shift_second(as_of, origin)) if as_of else 0
    else:
        zone = graph.planning.plant_timezone if graph.planning.shift_started_at else zone
        origin, earliest = job_clock(graph, shift_start, zone, as_of)
    scope = set(graph.orders if orders is None else orders)
    rows = operations if baseline_id is not None else allocations_by_operation(graph.schedules).values()
    full = stable and orders is None
    has_baseline = any(full or r.order_id in scope for r in rows)
    error = ""
    try:
        baseline = _anchors(rows, graph, None if full else scope, origin, zone)
    except (ValueError, TypeError, OverflowError) as exc:
        # Legacy objectives can schedule from a cut that lacks usable comparison clocks.
        if stable or horizon:
            raise
        baseline, error = {}, str(exc)
    anchors = {key: row for key, row in baseline.items() if earliest <= row.start_s < earliest + horizon}
    return FreezeContext(horizon, has_baseline, anchors, origin, zone, baseline_id, operations, baseline, weights, earliest, full, error)


def freeze_context(graph, order_ids, shift_start, plant_timezone, as_of, freeze_horizon_s, baseline_plan,
                   weights=(1, 1, 1), stable=False):
    if baseline_plan is not None:
        if not isinstance(baseline_plan, CandidatePlan) or baseline_plan.plant_namespace != graph.plant_namespace:
            raise ValueError("baseline_plan must be a candidate from the same plant")
        baseline_id, operations = baseline_plan.plan_id, baseline_plan.operations
    else:
        baseline_id, operations = None, ()
    return _context(graph, order_ids, shift_start, plant_timezone, as_of, freeze_horizon_s, baseline_id, operations,
                    weights, stable)


def replay_context(plan, graph, baseline_plan):
    if baseline_plan is not None:
        if (baseline_plan.plan_id != plan.baseline_plan_id or baseline_plan.operations != plan.baseline_operations
                or baseline_plan.plant_namespace != graph.plant_namespace):
            raise ValueError("Explicit baseline differs from the candidate's planning input")
    if plan.baseline_plan_id is None and plan.baseline_operations:
        raise ValueError("Graph baseline cannot carry explicit baseline operations")
    # A live poll can advance the wall clock without changing the window the planner was asked to protect.
    clock_cut = replace(graph, synced_at=plan.planning_cut_at) if plan.planning_cut_at else graph
    scope = None if plan.stability_scope_all else plan.order_ids or None
    return _context(clock_cut, scope, plan.shift_start, plan.plant_timezone, plan.as_of, plan.freeze_horizon_s,
                    plan.baseline_plan_id, plan.baseline_operations, plan.perturbation_weights, plan.objective == "reschedule_stable")


def freeze_fields(ctx, plan, graph):
    from ._freeze_evidence import violation_detail
    details = []
    actual = {instance_key(op): op for op in plan.operations}
    for key, anchor in sorted(ctx.anchors.items()) if plan.feasible else ():
        op = actual.get(key)
        if op is None or operation_seconds(op)[0] != anchor.start_s or set(op.resource_ids) != set(anchor.resource_ids):
            details.append(violation_detail(key, anchor, op, actual, graph, ctx, plan))
    return dict(freeze_horizon_s=ctx.horizon_s, has_baseline=ctx.has_baseline, baseline_plan_id=ctx.baseline_plan_id,
                baseline_operations=ctx.baseline_operations, frozen_violations_count=len(details),
                frozen_violation_details=tuple(details))
