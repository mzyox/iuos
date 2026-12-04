"""Translate a plant civil shift and unit routes into dispatchable UTC operations."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from iuos.domain import ScheduledOperation
from iuos.domain.flow import model_input
from iuos.domain.flow_instances import flow_task_index, route_instance
from iuos.domain.instances import instance_key
from iuos.domain.plan_identity import candidate_id

from ._allocations import preserves_execution, reservation_windows
from ._flow_model import FLOW_GOALS
from ._execution_windows import shift_anchor, shift_second
from ._schedule_time import flow_as_of


def check_flow_clock(plan, graph, *, live=False):
    if plan.wall_clock_bound is not graph.planning.wall_clock_bound:
        raise ValueError("Flow clock binding differs from the graph")
    if not plan.wall_clock_bound:
        if plan.planning_cut_at:
            raise ValueError("Fixed shifts cannot supply a wall-clock cut")
        return
    if not plan.planning_cut_at or not plan.as_of:
        raise ValueError("Missing flow planning cut or as_of")
    if plan.plan_id != candidate_id(plan):
        raise ValueError("Wall-clock flow candidate changed under its retained plan_id")
    if not live and plan.planning_cut_at != graph.synced_at:
        raise ValueError("Flow planning cut differs from the snapshot")
    flow_as_of(plan.planning_cut_at, plan.as_of)
    now = datetime.fromisoformat(graph.synced_at)
    if now < datetime.fromisoformat(plan.planning_cut_at):
        raise ValueError("Live snapshot predates the planning cut")
    earliest = max(now, datetime.fromisoformat(plan.as_of))
    locked = {instance_key(row) for row in graph.executions.values() if row.assignment_locked()}
    for op in plan.operations:
        if instance_key(op) not in locked and datetime.fromisoformat(op.starts_at) < earliest:
            raise ValueError("Pending flow operation starts before the scheduling cut")


@dataclass(frozen=True, slots=True, kw_only=True)
class SlottedOperation(ScheduledOperation):
    slot_id: str
    segment_id: str


def scheduled_flow_operations(scene, raw_plan):
    scene = model_input(scene)
    anchor = shift_anchor(scene)
    units = {unit["id"]: unit for unit in scene["units"]}
    operations = []
    for line, rows in sorted(raw_plan["stages"].items()):
        stage = scene["lines"][line]["stage"]
        for row in rows:
            unit = row["unit"]
            start, end = row["start_s"], row["end_s"]
            duration = end - start
            identity = route_instance(units[unit], stage, row.get("operation_instance_id"))
            identity["operation_id"] = (stage if units[unit].get("operation_instances") else f"{stage}/{unit}")
            identity.update({k: row[k] for k in identity if k in row})
            operation = ScheduledOperation
            if "slot_id" in row or "segment_id" in row:
                operation = SlottedOperation
                identity.update(slot_id=row["slot_id"], segment_id=row["segment_id"])
            operations.append(operation(
                units[unit]["order"], identity.pop("operation_id"), (line,), (anchor + timedelta(seconds=start)).isoformat(),
                (anchor + timedelta(seconds=end)).isoformat(), start // 60, end // 60,
                max(1, (duration + 59) // 60), quantity=1, duration_s=duration, start_s=start, end_s=end, **identity,
            ))
    return tuple(operations)


def matches_projection(plan, scene, graph, raw_plan):
    scene = model_input(scene)
    makespan = raw_plan.get("makespan_s")
    if plan.strategy_id and (
            plan.shift_started_at != scene["shift_started_at"] or plan.shift_started_at != graph.planning.shift_started_at or
            plan.plant_timezone != graph.planning.plant_timezone or plan.horizon_s > graph.planning.horizon_s or
            plan.order_ids != tuple(sorted(graph.orders)) or plan.makespan_s != makespan or
            plan.horizon_s != raw_plan.get("horizon_s") or plan.status != raw_plan.get("status") or
            plan.total_cost != raw_plan.get("total_cost") or plan.objective_score != raw_plan.get("objective_value") or
            plan.tardiness_s != raw_plan.get("tardiness_s") or plan.total_tardiness_s != raw_plan.get("total_tardiness_s")):
        return False
    if (not plan.feasible or (not plan.operations and any(u.get("status", "normal") == "normal" for u in scene["units"])) or
            plan.wall_clock_bound is not graph.planning.wall_clock_bound or
            raw_plan.get("status") not in ("FEASIBLE", "OPTIMAL") or type(makespan) is not int or
            plan.makespan_min != (makespan + 59) // 60 or plan.objective not in FLOW_GOALS or
            raw_plan.get("goal") != FLOW_GOALS[plan.objective] or plan.as_of != raw_plan.get("as_of") or
            plan.plant_namespace != graph.plant_namespace or graph.plant_namespace != scene["plant_namespace"] or
            plan.plant_timezone != scene["timezone"] or plan.shift_start != scene["shift_start"] or
            plan.allow_tardiness != raw_plan.get("allow_tardiness", False) or
            (plan.makespan_s and plan.makespan_s != makespan) or
            (plan.horizon_s and plan.horizon_s != raw_plan.get("horizon_s")) or
            (plan.allow_tardiness and (plan.tardiness_s != raw_plan.get("tardiness_s") or
                                      plan.total_tardiness_s != raw_plan.get("total_tardiness_s"))) or
            plan.version_tokens != graph.version_tokens):
        return False
    try:
        expected = scheduled_flow_operations(scene, raw_plan)
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
        return False

    return sorted(plan.operations, key=instance_key) == sorted(expected, key=instance_key)


def existing_line_windows(plan, graph, anchor):
    planned = {instance_key(op) for op in plan.operations}
    if graph.planning.flow:
        planned.update(flow_task_index(graph.planning.flow.to_model()["units"]))
    yield from shift_reservations(graph, planned, anchor, as_of=plan.as_of)


def shift_reservations(graph, planned, anchor, *, as_of=None):
    for allocation, start, end in reservation_windows(graph, planned, anchor, replace_shift=True, as_of=as_of):
        for line in allocation.resource_ids:
            yield line, start, end


def conflicting_executions(plan, graph, *, pre_shift=()):
    planned = {instance_key(op): op for op in plan.operations}
    orders = {order for order, _ in planned}
    seen = set()
    for record in graph.executions.values():
        if record.execution_id in pre_shift:
            continue
        key = instance_key(record)
        op = planned.get(key)
        if op is None:
            if record.order_id in orders and record.assignment_locked():
                yield record.execution_id
            continue
        if key in seen or (record.assignment_locked() and (
            len(op.resource_ids) != 1 or not preserves_execution(record, op, op.resource_ids[0], as_of=plan.as_of)
        )):
            yield record.execution_id
        seen.add(key)
