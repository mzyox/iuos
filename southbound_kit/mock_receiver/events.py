"""Resolve reported MES and telemetry references against the plant snapshot."""

from .topology import catalog, route_visits
from .wire import operation_instance_id


def _need(value, path, message):
    if not value:
        raise ValueError(f"{path} {message}")


def _compatible(op, resource):
    roles = {resource["resource_id"], resource["role"], *resource.get("groups", [])}
    return (not op["required_roles"] or not roles.isdisjoint(op["required_roles"])) and (
        set(op["required_capabilities"]) <= set(resource.get("capabilities", [])))


def _on_route(operation, unit, ops):
    # A unit already in process can publish only its remaining route.
    frontier = list(unit["route"])
    visited = set()
    while frontier:
        step = frontier.pop()
        if step == operation:
            return True
        if step not in visited:
            visited.add(step)
            frontier.extend(ops[step]["predecessor_ids"])
    return False


def _event_visit(event, unit, refs, definitions, ops, snapshot):
    op = event["operation_id"]
    fields = ("visit_index", "route_version", "operation_instance_id")
    def matches(identity):
        return identity["operation_id"] == op and all(event[k] == identity[k] for k in fields if k in event)

    visits = route_visits(unit, refs, definitions)
    selected = [(s, i) for s, i in visits if matches(i)]
    if selected:
        _need(len(selected) == 1, "$.visit_index", "重复过站事件须指明工序实例")
        spec, identity = selected[0]
        enhanced = any(k in event for k in fields) or identity["route_version"] or identity["visit_index"] > 1
        enhanced = enhanced or identity["operation_instance_id"] != operation_instance_id(op, unit["unit_id"])
        return spec, dict(event, **identity) if enhanced else event
    _need(op in ops and _on_route(op, unit, ops), "$.operation_id", "单件工艺路线中找不到过站工序")
    if any(k in event for k in fields):
        for row in snapshot["executions"]:
            if (row.get("unit_id"), row["operation_id"]) == (unit["unit_id"], op):
                visit = row.get("visit_index", 1)
                identity = dict(operation_id=op, visit_index=visit, route_version=row.get("route_version", ""),
                                operation_instance_id=row.get("operation_instance_id") or operation_instance_id(op, unit["unit_id"], visit))
                if matches(identity):
                    return ops[op], dict(event, **identity)
        _need(False, "$.operation_instance_id", "过站事件与工艺路线或已冻结实绩中的实例不符")
    return ops[op], event


def check_observations(snapshot, telemetry, stations):
    resources = {row["resource_id"]: row for row in snapshot["resources"]}
    units = {row["unit_id"]: row for row in snapshot["units"]}
    orders = {row["order_id"] for row in snapshot["orders"]}
    buffers = {row["buffer_id"]: row for row in snapshot["buffers"]}
    refs, definitions = catalog(snapshot["processes"]["operations"])
    ops = {**{op: specs[0] for op, specs in definitions.items()}, **refs}
    normalized = []
    for body, _ in telemetry:
        for i, row in enumerate(body["samples"]):
            _need(row["resource_id"] in resources, f"$.samples[{i}].resource_id", "找不到对应资源")
    for event, _ in stations:
        _need(event["order_id"] in orders, "$.order_id", "找不到对应订单")
        unit = units.get(event["unit_id"])
        _need(unit and unit["order_id"] == event["order_id"], "$.unit_id", "单件编号或所属订单不符")
        op, event = _event_visit(event, unit, refs, definitions, ops, snapshot)
        normalized.append(event)
        if "resource_id" in event:
            r = resources.get(event["resource_id"])
            _need(r and _compatible(op, r), "$.resource_id", "工位与过站工序不符")
        else:
            buf = buffers.get(event["buffer_id"])
            _need(buf, "$.buffer_id", "找不到过站缓冲区")
            neighbors = list(buf["downstream_ids"])
            if event["kind"] == "buffer_enter":
                neighbors.extend(buf["upstream_ids"])
            _need(any(r in resources and _compatible(op, resources[r]) for r in neighbors),
                  "$.buffer_id", "工序不属于该缓冲区相邻工段")
    return normalized
