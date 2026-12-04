"""Calendar-aware window and deadline conversion relative to a shift origin."""

from datetime import UTC, date, datetime, time, timedelta
from math import ceil

from iuos.domain.plant_time import plant_zone, shift_origin


APPROVAL_WINDOW_SECONDS = 180


def flow_as_of(captured_at, as_of):
    captured = datetime.fromisoformat(captured_at)
    if captured.utcoffset() is None:
        raise ValueError("Wall-clock scheduling requires a timezone-aware snapshot")
    if as_of is None:
        if captured.microsecond:
            captured = captured.replace(microsecond=0) + timedelta(seconds=1)
        return captured.isoformat()
    requested = datetime.fromisoformat(as_of)
    if requested.utcoffset() is None or requested.microsecond or requested < captured:
        raise ValueError("as_of must be timezone-aware, aligned to seconds and no earlier than the snapshot")
    return as_of


def _align_tz(instant: datetime, reference: datetime) -> datetime:
    tz = reference.tzinfo or UTC
    if instant.tzinfo is None:
        return instant.replace(tzinfo=tz)
    return instant.astimezone(tz)


def parse_instant(value: str, reference: datetime, *, end_of_day: bool = False) -> datetime:
    text = value.strip()
    if not text:
        raise ValueError("Timestamp is empty")
    if len(text) == 10:
        clock = time(23, 59, 59) if end_of_day else time(0, 0)
        return datetime.combine(date.fromisoformat(text), clock, tzinfo=reference.tzinfo or UTC)
    try:
        return _align_tz(datetime.fromisoformat(text), reference)
    except ValueError:
        return datetime.combine(reference.date(), time.fromisoformat(text), tzinfo=reference.tzinfo or UTC)


def job_clock(graph, shift_start, zone, as_of=None):
    fixed = graph.planning.shift_started_at
    if fixed:
        origin = datetime.fromisoformat(fixed)
        if origin.utcoffset() is None or origin.microsecond:
            raise ValueError("shift_started_at must be timezone-aware and aligned to seconds")
        origin = origin.astimezone(UTC)
    else:
        origin = shift_origin(fallback_reference(graph), shift_start, zone)
    now = origin if fixed and not graph.planning.wall_clock_bound else fallback_reference(graph)
    if as_of is not None:
        now = datetime.fromisoformat(as_of)
        if now.utcoffset() is None or now.microsecond:
            raise ValueError("as_of must be timezone-aware and aligned to seconds")
    return origin, max(0, ceil((now.astimezone(UTC) - origin).total_seconds()))


def operation_seconds(operation):
    start = operation.start_s if operation.start_s is not None else operation.start_min * 60
    end = operation.end_s if operation.end_s is not None else operation.end_min * 60
    return start, end


def interval_window(starts_at: str, ends_at: str, origin: datetime, plant_timezone="UTC") -> tuple[int, int]:
    local_origin = origin.astimezone(plant_zone(plant_timezone))
    start = parse_instant(starts_at, local_origin)
    end = parse_instant(ends_at, local_origin)
    if end < start and len(starts_at.strip()) < 10 and len(ends_at.strip()) < 10:
        end += timedelta(days=1)
    return (start.astimezone(UTC) - origin) // timedelta(seconds=1), ceil((end.astimezone(UTC) - origin).total_seconds())


def allocation_window(allocation, origin: datetime, plant_timezone="UTC") -> tuple[int, int]:
    if allocation.starts_at and allocation.ends_at:
        return interval_window(allocation.starts_at, allocation.ends_at, origin, plant_timezone)
    return allocation.start_min * 60, allocation.end_min * 60


def effective_due_seconds(order, origin: datetime, plant_timezone="UTC") -> int | None:
    if order.due_s is not None:
        return order.due_s
    due_at = (order.due_at or "").strip()
    if not due_at:
        return order.due_minutes * 60 if order.due_minutes > 0 else None
    local_origin = origin.astimezone(plant_zone(plant_timezone))
    due = parse_instant(due_at, local_origin, end_of_day=True)
    calendar_due = (due.astimezone(UTC) - origin) // timedelta(seconds=1)
    if due.date() == local_origin.date() and order.due_minutes > 0:
        return min(calendar_due, order.due_minutes * 60)
    return calendar_due


def fallback_reference(graph):
    try:
        parsed = datetime.fromisoformat(graph.synced_at)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return datetime(2000, 1, 1, tzinfo=UTC)
