"""Convert local material receipt clocks to solver seconds."""

from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from math import ceil
import re
from typing import Any, Mapping

from .models import WorkOrder
from .source_schema import COLUMNS
from .plant_time import plant_zone


_CLOCK = re.compile(r"([0-9]{1,2}):([0-9]{1,2})(?::([0-9]{1,2})(?:\.([0-9]{1,6}))?)?")
_FRAPPE_MICROSECONDS = re.compile(r"([0-9]{1,2}):([0-9]{1,2}):([0-9])(?:\.([0-9]{1,5}))?[eE]-0?([1-6])")


def local_shift_start(scene):
    return datetime.combine(date.fromisoformat(scene["date"]), time.fromisoformat(scene["shift_start"]),
                            plant_zone(scene["timezone"]))


def shift_orders(scene, order_ids=None):
    anchor = local_shift_start(scene)
    orders = []
    items = defaultdict(set)
    item_field = tuple(COLUMNS["attributes"].values())[-1]
    for unit in scene[COLUMNS["units"]]:
        items[unit["order"]].add(unit[item_field])  # Native item_code without the plant prefix.
    for row in scene["orders"]:
        if order_ids is None or row["id"] in order_ids:
            due = (anchor.astimezone(UTC) + timedelta(seconds=row["due_s"])).astimezone(anchor.tzinfo)
            codes = sorted(items[row["id"]])
            label = " / ".join(codes) + (f"（{len(codes)} 款）" if len(codes) > 1 else "")
            orders.append(WorkOrder(row["id"], label, row["quantity"], "shift", due.isoformat(),
                                    due_minutes=row["due_s"] // 60, due_s=row["due_s"],
                                    tardiness_weight=row.get("tardiness_weight", 1)))
    return tuple(orders)


def material_clock(value: str) -> time:
    """Parse a local Frappe Time value with up to six fractional digits."""
    if isinstance(value, str):
        value = value.strip()
        if match := _CLOCK.fullmatch(value):
            hour, minute, second, fraction = match.groups()
            return time(int(hour), int(minute), int(second or 0), int((fraction or "0").ljust(6, "0")))
        # Frappe can serialize fractional seconds as 8:41:1e-06.
        if match := _FRAPPE_MICROSECONDS.fullmatch(value):
            hour, minute, whole, decimals, exponent = match.groups()
            fraction = "0" * (int(exponent) - 1) + whole + (decimals or "")
            if len(fraction) <= 6:
                return time(int(hour), int(minute), microsecond=int(fraction.ljust(6, "0")))
    raise ValueError("expected a local time H:M[:S[.ffffff]]")


def material_availability(value: str, calendar: Mapping[str, Any]) -> tuple[str, int]:
    """Return the normalized clock and first whole shift second it is available."""
    clock = material_clock(value)
    day = date.fromisoformat(calendar["date"])
    start = time.fromisoformat(calendar["shift_start"])
    zone = plant_zone(calendar["timezone"])
    if clock < start:
        return clock.isoformat(), 0
    arrival = datetime.combine(day, clock, zone).astimezone(UTC)
    opening = datetime.combine(day, start, zone).astimezone(UTC)
    return clock.isoformat(), max(0, ceil((arrival - opening).total_seconds()))
