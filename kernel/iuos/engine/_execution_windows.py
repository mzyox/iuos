"""Resolve immutable MES occupancy on the plant shift timeline."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from iuos.domain.flow import model_input
from iuos.domain.flow_instances import flow_task_index, route_instance
from iuos.domain.instances import instance_fields, instance_key
from iuos.domain.plant_time import plant_zone


def shift_anchor(scene):
    if hasattr(scene, "to_model"):
        scene = scene.to_model()
    return datetime.combine(date.fromisoformat(scene["date"]), time.fromisoformat(scene["shift_start"]),
                            plant_zone(scene["timezone"])).astimezone(UTC)


def shift_second(instant, anchor):
    parsed = datetime.fromisoformat(instant)
    if parsed.tzinfo is None:
        raise ValueError("operation times must include their UTC offset")
    delta = parsed.astimezone(UTC) - anchor
    if delta.microseconds:
        raise ValueError("operation times must be aligned to whole seconds")
    return delta // timedelta(seconds=1)


def locked_window(record, allocation=None):
    planned_start = record.starts_at or (allocation.starts_at if allocation else "")
    planned_end = record.ends_at or (allocation.ends_at if allocation else "")
    start = datetime.fromisoformat(record.actual_starts_at or planned_start)
    end = datetime.fromisoformat(record.actual_ends_at or planned_end)
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("实绩时间缺少时区")
    if end <= start and record.actual_starts_at and not record.actual_ends_at:
        # An overdue start still reserves the approved processing duration.
        end = start + (datetime.fromisoformat(planned_end) - datetime.fromisoformat(planned_start))
    if end <= start:
        raise ValueError("实绩结束时间必须晚于开始时间")
    return start.astimezone(UTC), end.astimezone(UTC)


def rolling_window(record, as_of, allocation=None):
    """Reserve the reported line using MES actuals and the approved processing duration."""
    if as_of is None:
        raise ValueError("盘中重排需要指定 as_of")
    cutoff = datetime.fromisoformat(as_of)
    if not record.actual_starts_at or cutoff.utcoffset() is None:
        raise ValueError(f"开工实绩缺失或 as_of 缺少时区：{record.execution_id}")
    start = datetime.fromisoformat(record.actual_starts_at)
    if start.utcoffset() is None or start > cutoff:
        raise ValueError(f"实际开工缺少时区或晚于 as_of：{record.execution_id}")
    if record.state == "completed" and record.actual_ends_at:
        end = datetime.fromisoformat(record.actual_ends_at)
        if end.utcoffset() is None or end <= start or end > cutoff:
            raise ValueError(f"实际完工时间无效或晚于 as_of：{record.execution_id}")
    elif record.state == "running" and not record.actual_ends_at:
        planned_start = datetime.fromisoformat(record.starts_at or (allocation.starts_at if allocation else ""))
        planned_end = datetime.fromisoformat(record.ends_at or (allocation.ends_at if allocation else ""))
        if planned_start.utcoffset() is None or planned_end.utcoffset() is None or planned_end <= planned_start:
            raise ValueError(f"缺少有效的批准工时：{record.execution_id}")
        duration = planned_end - planned_start
        end = start + duration
        if end <= cutoff:
            end = cutoff + duration
    else:
        raise ValueError(f"工序状态与开完工实绩不一致：{record.execution_id}")
    return start.astimezone(UTC), end.astimezone(UTC)


@dataclass(frozen=True)
class ShiftLock:
    line: str
    start: int
    end: int
    state: str
    stage: str
    unit_id: str
    identity: dict
    slot_id: str = ""


def shift_progress(scene, executions, as_of=None):
    scene = model_input(scene)
    anchor = shift_anchor(scene)
    cutoff = shift_second(as_of, anchor) if as_of is not None else 0
    locked, frontiers = {}, {None: max(0, cutoff)}
    units = {row["id"]: row for row in scene["units"]}
    tasks = flow_task_index(units.values())
    for row in executions:
        if not row.assignment_locked():
            continue
        unit, line = units.get(row.unit_id), scene["lines"].get(row.resource_id)
        if unit is None or line is None or unit["order"] != row.order_id:
            raise ValueError(f"无法匹配已开工工序的单件、订单或资源：{row.execution_id}")
        stage = line["stage"]
        key = instance_key(row)
        expected = route_instance(unit, stage, row.operation_instance_id)
        if (key in locked or tasks.get(key) != (stage, row.unit_id) or
                row.operation_id not in (stage, f"{stage}/{row.unit_id}") or row.visit_index != expected["visit_index"]):
            raise ValueError(f"已开工工序与生产路线不一致：{row.execution_id}")
        start, end = [shift_second(t.isoformat(), anchor) for t in rolling_window(row, as_of)]
        slot = getattr(row, "slot_id", "")
        if slots := scene.get("resource_slots", {}).get(row.resource_id):
            if (slot not in slots or row.segment_id != scene["segment_id"] or end <= 0
                    or row.route_version != expected["route_version"]):
                raise ValueError(f"Invalid explicit slot or shift lock: {row.execution_id}")
        locked[key] = ShiftLock(row.resource_id, start, end, row.state, stage, row.unit_id,
                                dict(operation_id=row.operation_id, **instance_fields(row)), slot)
        location = (row.resource_id, slot) if slot else row.resource_id
        frontiers[location] = max(frontiers.get(location, 0), end)
    return locked, frontiers
