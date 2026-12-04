"""Compare the APS reservations and MES facts used to pin existing work."""

from datetime import UTC, datetime

from iuos.domain.instances import instance_fields
from iuos.domain.rework import routed_units
from ._fidelity_operations import identity
from iuos.domain.fidelity import FidelityError


def _instant(value):
    if not value:
        return ""
    date = datetime.fromisoformat(value)
    if date.utcoffset() is None:
        raise FidelityError("Ambiguous lock timestamp", missing_constraints=({"timestamp": value},))
    return date.astimezone(UTC).isoformat()


def source_locks(view):
    flow = view["plant"]["planning_model"] == "flow_sequence"
    catalog = {op["operation_instance_id"]: op["operation_id"] for op in view["processes"]["operations"] if op.get("operation_instance_id")}
    assembly = view["assemblies"] or routed_units(view["units"], flow, catalog)

    def operation(row):
        legacy = not {"operation_instance_id", "visit_index", "route_version"}.intersection(row)
        return row["operation_id"] + ("/" + row["unit_id"] if flow and legacy and not assembly else "")

    def lock_identity(row):
        values = identity(row)
        if (not flow and not assembly
                and values["unit_id"] and not {"operation_instance_id", "visit_index", "route_version"}.intersection(row)):
            unit = next((u for u in view["units"] if u["unit_id"] == values["unit_id"]), {})
            routed = unit.get("route", [])
            bound = any({"operation_instance_id", "unit_id", "visit_index", "route_version"}.intersection(op)
                        for op in view["processes"]["operations"] if op["operation_id"] == row["operation_id"])
            if not bound and not unit.get("operation_instances") and len(set(routed)) == len(routed):
                values["operation_instance_id"] = row["operation_id"]
        return values

    def allocation(r):
        return dict(order_id=r["order_id"], operation_id=operation(r), **lock_identity(r), resource_ids=sorted(r["resource_ids"]),
                    starts_at=_instant(r["starts_at"]), ends_at=_instant(r["ends_at"]), quantity=r["quantity"])

    def execution(r):
        return dict(order_id=r["order_id"], operation_id=operation(r), **lock_identity(r), state=r["state"],
                    completed_quantity=r["completed_quantity"], resource_id=r.get("resource_id", ""),
                    process_version=r.get("process_version", ""),
                    **{k: _instant(r.get(k)) for k in ("starts_at", "ends_at", "actual_starts_at", "actual_ends_at")})

    def rows(name, ident, project):
        result = {}
        for row in view[name]:
            if row[ident] in result:
                raise FidelityError("Duplicate lock identity", missing_constraints=({ident: row[ident]},))
            result[row[ident]] = {**project(row), **{k: row[k] for k in ("slot_id", "batch_id", "segment_id") if k in row}}
        return result

    return dict(schedules=rows("schedules", "allocation_id", allocation),
                executions=rows("executions", "execution_id", execution))


def graph_locks(graph):
    allocations = {}
    for key, row in graph.schedules.items():
        qty = row.quantity if row.quantity is not None else graph.orders[row.order_id].quantity
        allocations[key] = dict(order_id=row.order_id, operation_id=row.operation_id, **instance_fields(row), resource_ids=sorted(row.resource_ids),
                                starts_at=_instant(row.starts_at), ends_at=_instant(row.ends_at), quantity=qty)
    executions = {}
    for key, row in graph.executions.items():
        executions[key] = dict(order_id=row.order_id, operation_id=row.operation_id, **instance_fields(row), state=row.state,
                               completed_quantity=row.completed_quantity, resource_id=row.resource_id,
                               process_version=row.process_version, starts_at=_instant(row.starts_at),
                               ends_at=_instant(row.ends_at), actual_starts_at=_instant(row.actual_starts_at),
                               actual_ends_at=_instant(row.actual_ends_at))
    for records, projection in ((graph.schedules, allocations), (graph.executions, executions)):
        for key, row in records.items():
            for field in ("slot_id", "batch_id", "segment_id"):
                if value := getattr(row, field, ""):
                    projection[key][field] = value
    return dict(schedules=allocations, executions=executions)
