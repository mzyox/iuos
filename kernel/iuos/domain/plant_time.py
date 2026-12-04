"""Plant civil-day boundaries expressed as instants on the UTC timeline."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo


def plant_zone(name):
    return UTC if name == "UTC" else ZoneInfo(name)


def shift_origin(instant, shift_start, timezone_name, *, containing=False):
    zone = plant_zone(timezone_name)
    local_day = instant.astimezone(zone).date()
    clock = time.fromisoformat(shift_start)
    if clock.tzinfo is not None:
        raise ValueError("shift_start must be a local wall clock time")
    # fold=0 chooses the first occurrence in autumn; a skipped clock time
    # advances by the spring gap when converted to UTC.
    origin = datetime.combine(local_day, clock, zone).astimezone(UTC)
    if containing and instant < origin:
        origin = datetime.combine(local_day - timedelta(days=1), clock, zone).astimezone(UTC)
    return origin


def shift_minutes(instant, shift_start, timezone_name="UTC"):
    origin = shift_origin(instant, shift_start, timezone_name, containing=True)
    return int((instant.astimezone(UTC) - origin) // timedelta(minutes=1))


def allocation_minutes(start: datetime, end: datetime, shift_start: str, timezone_name: str = "UTC") -> tuple[int, int]:
    start_min = shift_minutes(start, shift_start, timezone_name)
    elapsed = end.astimezone(UTC) - start.astimezone(UTC)
    return start_min, start_min + int(elapsed // timedelta(minutes=1))
