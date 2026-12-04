"""Validate native shift material records before solving or diagnosis."""

from collections import defaultdict
from datetime import datetime

from iuos.domain.plant_time import plant_zone
from iuos.domain.shift_time import material_availability, material_clock
from ._execution_windows import shift_anchor, shift_second


def _rows(materials, field):
    rows = materials.get(field)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError(f"materials.{field} must be an array of objects")
    return rows


def _text(row, field):
    value = row.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Material {field} must be a nonempty string")
    return value


def _quantity(row):
    value = row.get("quantity")
    if type(value) is not int or value <= 0:
        raise ValueError("Material quantity must be a positive integer")
    return value


def _validate_availability(row, calendar):
    value = _text(row, "available_at")
    offset = row.get("available_s")
    if type(offset) is not int or offset < 0 and "available_timestamp" not in row:
        raise ValueError("Material available_s must be a nonnegative integer")
    try:
        if "available_timestamp" in row:
            timestamp = row["available_timestamp"]
            anchor = shift_anchor(calendar)
            local = datetime.fromisoformat(timestamp).astimezone(plant_zone(calendar["timezone"]))
            canonical, expected_offset = local.time().isoformat(), shift_second(timestamp, anchor)
        elif calendar is None:
            canonical, expected_offset = material_clock(value).isoformat(), offset
        else:
            canonical, expected_offset = material_availability(value, calendar)
    except ValueError as exc:
        raise ValueError(f"Material available_at is invalid: {exc}") from exc
    if canonical != value:
        raise ValueError("Material available_at must be a canonical local clock time")
    if expected_offset != offset:
        raise ValueError("Material available_s must match available_at within the shift calendar")


def _supplies(rows, scene):
    calendar = scene if all(field in scene for field in ("date", "shift_start", "timezone")) else None
    supplies = defaultdict(list)
    ids = set()
    for row in rows:
        supply_id, item = _text(row, "id"), _text(row, "item")
        if supply_id in ids:
            raise ValueError(f"Duplicate material supply id {supply_id}")
        ids.add(supply_id)
        _text(row, "source_doc")
        _quantity(row)
        _validate_availability(row, calendar)
        supplies[item].append(row)
    for receipts in supplies.values():
        receipts.sort(key=lambda row: (row["available_s"], row["id"]))
    return supplies


