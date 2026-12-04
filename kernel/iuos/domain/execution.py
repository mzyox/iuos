"""Operator-reported MES state and actual timestamps."""

from dataclasses import replace
from datetime import UTC, datetime


def execution_instant(value):
    try:
        instant = datetime.fromisoformat(value)
        if instant.utcoffset() is not None:
            return instant.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        pass
    raise ValueError("报工时间必须是含时区的 ISO 8601 时间。")


def transitioned_record(record, action, *, occurred_at=None, completed_quantity=None):
    instant = datetime.now(UTC).replace(microsecond=0) if occurred_at is None else execution_instant(occurred_at)
    if instant.microsecond:
        raise ValueError("报工时间须精确到整秒。")
    stamp = instant.isoformat()
    if action == "start":
        if record.state != "scheduled" or record.completed_quantity != 0 or record.actual_starts_at or record.actual_ends_at:
            raise ValueError("仅待开工且尚无报工实绩的工序可以开工。")
        if completed_quantity is not None:
            raise ValueError("开工时不能填报完工数量。")
        return replace(record, state="running", actual_starts_at=stamp)
    if action != "complete":
        raise ValueError("操作必须为 start 或 complete。")
    if record.state != "running" or record.completed_quantity != 0 or record.actual_ends_at:
        raise ValueError("仅执行中且尚未报工的工序可以完工。")
    start = record.actual_starts_at or record.starts_at
    if start and instant <= execution_instant(start):
        raise ValueError("完工时间必须晚于开工时间。")
    quantity = 1 if completed_quantity is None else completed_quantity
    if type(quantity) is not int or quantity < 1:
        raise ValueError("完工数量必须是正整数。")
    return replace(record, state="completed", completed_quantity=quantity, actual_ends_at=stamp)
