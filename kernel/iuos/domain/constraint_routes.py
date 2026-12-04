"""Coverage of native operation identities and physical routes in a batch order."""

from collections import Counter


def _matches(unit, process):
    route, ops = unit["route"], process.operations
    if len(route) != len(ops):
        return False
    bindings = unit.get("operation_instances")
    if bindings is not None and len(bindings) != len(route):
        return False
    for index, (ref, op) in enumerate(zip(route, ops)):
        if ref not in (op.operation_id, op.operation_instance_id) or op.unit_id and op.unit_id != unit["unit_id"]:
            return False
        if bindings is not None:
            row = bindings[index]
            if any(row[k] != getattr(op, k) for k in ("operation_id", "operation_instance_id", "visit_index",
                                                       "route_version", "unit_id") if k in row):
                return False
        if unit.get("route_version") and not (bindings and "route_version" in bindings[index]):
            if op.route_version != unit["route_version"]:
                return False
    return True


def discrete_routes(graph, sources):
    for process in graph.processes.values():
        counts = Counter(op.operation_instance_id for op in process.operations)
        sources["ambiguous_operation_instance"].update(k for k, n in counts.items() if n > 1)
    for unit in graph.units:
        if unit["unit_kind"] != "primary" or unit["status"] in ("hold", "scrapped"):
            continue
        order = graph.orders.get(unit["order_id"])
        process = graph.processes.get(order.process_key) if order else None
        if process is None or not _matches(unit, process):
            sources["unit_routing"].add(unit["unit_id"])
