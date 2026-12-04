"""Translate native ERPNext Job Card time logs and submission into operator progress."""

from datetime import UTC, datetime
from decimal import Decimal

from iuos.domain import ExecutionRecord

from ._values import timestamp
from .http_client import AdapterError


def _instant(value, zone):
    native = datetime.fromisoformat(value)
    return (native if native.tzinfo else native.replace(tzinfo=zone)).astimezone(UTC)


def _native_time(stamp, zone):
    local = timestamp(stamp).astimezone(zone)
    text = local.replace(tzinfo=None).isoformat(sep=" ")
    if _instant(text, zone) != timestamp(stamp):
        raise ValueError("Job Card 的本地时间字段无法区分本次夏令时重复时段。")
    return text


def execution(row, aliases, zone):
    quantity = Decimal(str(row.get("total_completed_qty") or 0))
    if not quantity.is_finite() or quantity != quantity.to_integral_value() or quantity < 0:
        raise AdapterError(f"ERPNext Job Card {row['name']} requires a nonnegative whole completed quantity")
    resource = row.get("workstation") or ""
    logs = row.get("time_logs") or []
    starts = [_instant(log["from_time"], zone) for log in logs if log.get("from_time")]
    ends = [_instant(log["to_time"], zone) for log in logs if log.get("to_time")]
    if row.get("actual_start_date"):
        starts.append(_instant(row["actual_start_date"], zone))
    if row.get("actual_end_date"):
        ends.append(_instant(row["actual_end_date"], zone))
    status = str(row["status"]).strip().casefold()
    if status == "completed" or row.get("docstatus") == 1:
        state = "completed"
    elif logs or starts or quantity or status in ("work in progress", "on hold"):
        state = "running"
    elif status in ("open", "material transferred", "partially transferred"):
        state = "scheduled"
    else:
        raise AdapterError(f"ERPNext Job Card {row['name']} has unsupported status {status!r}")
    schedule = row.get("scheduled_time_logs") or ()
    planned_start = min((_instant(log["from_time"], zone) for log in schedule if log.get("from_time")), default=None)
    planned_end = max((_instant(log["to_time"], zone) for log in schedule if log.get("to_time")), default=None)
    if not schedule and row.get("expected_start_date") and row.get("expected_end_date"):
        planned_start = _instant(row["expected_start_date"], zone)
        planned_end = _instant(row["expected_end_date"], zone)
    return ExecutionRecord(row["name"], row["work_order"], row.get("custom_iuos_operation_id") or row["operation"],
                           state, int(quantity), aliases.get(resource, resource) if aliases else resource,
                           row.get("custom_iuos_process_version") or "",
                           starts_at=planned_start.isoformat() if planned_start else "",
                           ends_at=planned_end.isoformat() if planned_end else "",
                           unit_id=row.get("custom_iuos_unit_id") or "", visit_index=row.get("custom_iuos_visit_index") or 1,
                           operation_instance_id=row.get("custom_iuos_operation_instance_id") or "",
                           route_version=row.get("custom_iuos_route_version") or "",
                           actual_starts_at=min(starts).isoformat() if starts else "",
                           actual_ends_at=max(ends).isoformat() if ends and state == "completed" else "")


def planned_window(record, zone):
    if not record.starts_at and not record.ends_at:
        return {"expected_start_date": None, "expected_end_date": None, "scheduled_time_logs": [], "time_required": 0}
    start, end = (timestamp(value) for value in (record.starts_at, record.ends_at))
    if end <= start or start.microsecond or end.microsecond:
        raise AdapterError("Job Card dispatch times must be increasing whole seconds")
    left, right = _native_time(record.starts_at, zone), _native_time(record.ends_at, zone)
    minutes = round((end - start).total_seconds() / 60, 6)
    return {"expected_start_date": left, "expected_end_date": right, "time_required": minutes,
            "scheduled_time_logs": [{"from_time": left, "to_time": right, "time_in_mins": minutes}]}
