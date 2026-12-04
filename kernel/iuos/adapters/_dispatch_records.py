"""Native dispatch fields and durable Saga evidence."""

from datetime import datetime

from iuos.domain import ExecutionRecord, sha256_hex
from iuos.domain.instances import instance_fields, default_instance_id
from ._values import plain_json

_FIELDS = ("dispatch_key", "execution_id", "plant_namespace", "order_id", "sales_order",
           "operation_id", "unit_id", "operation_instance_id", "visit_index", "route_version", "resource_id", "state", "completed_quantity",
           "starts_at", "ends_at", "process_version", "actual_starts_at", "actual_ends_at")
_IDENTITY = ("dispatch_key", "execution_id", "plant_namespace", "order_id", "sales_order", "operation_id", "unit_id",
             "operation_instance_id", "visit_index", "route_version")


def _fields(row):
    if row is None:
        return None
    fields = {key: row.get(key) for key in _FIELDS}
    fields.update({key: row.get(key) or "" for key in ("unit_id", "sales_order", "actual_starts_at", "actual_ends_at")})
    fields["visit_index"] = row.get("visit_index") or 1
    fields["route_version"] = row.get("route_version") or ""
    fields["operation_instance_id"] = row.get("operation_instance_id") or default_instance_id(
        fields["operation_id"], fields["unit_id"], fields["visit_index"])
    return fields


def receipt_data(compensation):
    data = {"written": {}, "revisions": {}, **plain_json(compensation)}
    for group in ("original", "intended", "written"):
        data[group] = {key: _fields(row) for key, row in data[group].items()}
    return data


def normalized_preview(reviewed):
    return {key: {**row, "restore": _fields(row["restore"]), "current": _fields(row["current"])}
            for key, row in plain_json(reviewed).items()}


def _execution(row):
    return ExecutionRecord(row["execution_id"], row["order_id"], row["operation_id"], row["state"],
                           row["completed_quantity"], row["resource_id"], row["process_version"],
                           row["starts_at"], row["ends_at"], unit_id=row.get("unit_id") or "",
                           operation_instance_id=row.get("operation_instance_id") or "",
                           visit_index=row.get("visit_index") or 1, route_version=row.get("route_version") or "",
                           actual_starts_at=row.get("actual_starts_at") or "", actual_ends_at=row.get("actual_ends_at") or "")


def _versions(rows, orders):
    tokens = {order: [] for order in orders}
    for name, row in rows.items():
        tokens[row["order_id"]].append((name, row["modified"]))
    return {order: sha256_hex(sorted(items)) for order, items in tokens.items()}


def _assignment(record, plant, sales_order):
    start, end = datetime.fromisoformat(record.starts_at), datetime.fromisoformat(record.ends_at)
    if start.utcoffset() is None or end.utcoffset() is None or end <= start:
        raise ValueError("MES dispatch requires an increasing pair of timezone-aware timestamps")
    if type(record.completed_quantity) is not int or record.completed_quantity < 0:
        raise ValueError("MES completed quantity must be a nonnegative integer")
    return dict(dispatch_key=sha256_hex((plant, record.execution_id)), execution_id=record.execution_id,
                plant_namespace=plant, order_id=record.order_id, sales_order=sales_order,
                operation_id=record.operation_id, **instance_fields(record), resource_id=record.resource_id,
                state=record.state, completed_quantity=record.completed_quantity,
                starts_at=record.starts_at, ends_at=record.ends_at, process_version=record.process_version,
                actual_starts_at=record.actual_starts_at, actual_ends_at=record.actual_ends_at)
