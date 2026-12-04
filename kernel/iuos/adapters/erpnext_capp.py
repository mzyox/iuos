"""Map only submitted ERPNext BOMs and their routing operations."""

from decimal import Decimal, InvalidOperation
import re

from iuos.domain import OperationSpec, ProcessSpec

from ._frappe import FrappeClient, id_filter
from ._values import parameters, split_names
from .http_client import AdapterError

_CAP_TOKEN = re.compile(r"^[A-Za-z0-9_.\-]+$")


def _description_capabilities(raw):
    if not isinstance(raw, str) or not raw.strip():
        return ()
    tokens = [part.strip() for part in raw.split(",") if part.strip()]
    return tuple(tokens) if tokens and all(_CAP_TOKEN.match(token) for token in tokens) else ()


class ERPNextCappAdapter:
    def __init__(self, base_url, api_key="", api_secret="", site_host="frontend", *, transport=None):
        self._erp = FrappeClient(base_url, api_key, api_secret, site_host, transport)

    def health(self):
        return self._erp.ping()

    def read_processes(self, process_ids=None) -> tuple[ProcessSpec, ...]:
        if process_ids is not None and not process_ids:
            return ()
        wanted = None if process_ids is None else set(process_ids)
        filters = (("docstatus", "=", 1), *id_filter("name", process_ids))
        processes = []
        for row in self._erp.list("BOM", ("name", "docstatus"), filters):
            if row["docstatus"] != 1 or (wanted is not None and row["name"] not in wanted):
                continue
            bom = self._erp.document("GET", "BOM", row["name"])
            if bom["docstatus"] == 1:
                processes.append(_process(bom))
        return tuple(processes)


def _seconds(raw, label, *, factor=1, positive=False):
    try:
        value = Decimal(str(raw)) * factor
    except InvalidOperation as exc:
        raise AdapterError(f"Invalid {label}") from exc
    if not value.is_finite() or value < 0 or (positive and not value) or value != value.to_integral_value():
        raise AdapterError(f"{label} must be {'positive' if positive else 'nonnegative'} whole seconds")
    return int(value)


def _components(bom, operations):
    rows = []
    for item in bom.get("items", ()):
        if not operations:
            raise AdapterError(f"BOM {bom['name']} has material requirements without operations")
        instance = item.get("custom_iuos_operation_instance_id")
        operation = item.get("operation")
        matches = [op for op in operations if operation in (op.name, op.operation_id)] if operation else operations[:1]
        if instance:
            matches = [op for op in operations if op.operation_instance_id == instance]
        if len(matches) != 1:
            raise AdapterError(f"BOM {bom['name']} has an ambiguous or unknown material operation {operation}")
        rows.append(dict(item=item["item_code"], operation_id=matches[0].operation_id,
                         **({"operation_instance_id": matches[0].operation_instance_id} if instance or matches[0].operation_instance_id != matches[0].operation_id else {}),
                         quantity=str(item.get("stock_qty", item.get("qty"))),
                         output_qty=str(bom.get("quantity", 1))))
    return tuple(rows)


def _process(bom):
    operations = []
    by_sequence = {}
    rows = sorted(bom.get("operations", ()), key=lambda row: (row.get("sequence_id") or 0, row.get("idx", 0)))
    sequenced = any(r.get("sequence_id") for r in rows)
    for index, row in enumerate(rows, 1):
        operation_id = row.get("custom_iuos_operation_id") or row["operation"]
        sequence = (row.get("sequence_id") or 0) if sequenced else index
        earlier = [key for key in by_sequence if key < sequence]
        predecessors = tuple(by_sequence[max(earlier)]) if earlier else ()
        roles = row.get("custom_iuos_roles") or row.get("workstation_type") or row.get("workstation")
        label = f"BOM {bom['name']} operation {operation_id}"
        seconds = _seconds(row.get("time_in_mins"), label, factor=60, positive=True)
        params = parameters(row.get("custom_iuos_parameters"))
        lag = _seconds(row.get("custom_iuos_min_lag_s") or params.get("min_lag_s", 0), label + " minimum lag")
        # ERPNext defaults a blank description to the operation name, which is not a skill.
        description = row.get("description")
        capabilities = split_names(row.get("custom_iuos_capabilities"))
        if not capabilities and description != row["operation"]:
            capabilities = _description_capabilities(description)
        operations.append(OperationSpec(
            operation_id, row["operation"], (seconds + 59) // 60, split_names(roles),
            frozenset(capabilities),
            predecessors, params, duration_s=seconds, min_lag_s=lag,
            operation_instance_id=row.get("custom_iuos_operation_instance_id") or "", unit_id=row.get("custom_iuos_unit_id") or "",
            visit_index=row.get("custom_iuos_visit_index") or 1, route_version=row.get("custom_iuos_route_version") or "",
        ))
        instance = operations[-1].operation_instance_id
        if any(op.operation_instance_id == instance for op in operations[:-1]):
            raise AdapterError(f"BOM {bom['name']} repeats operation identifier {instance}")
        by_sequence.setdefault(sequence, []).append(instance)
    metadata = parameters(bom.get("custom_iuos_parameters"))
    metadata["component_requirements"] = _components(bom, operations)
    return ProcessSpec(bom["name"], str(bom.get("custom_iuos_version") or bom["modified"]),
                       tuple(operations), metadata)
