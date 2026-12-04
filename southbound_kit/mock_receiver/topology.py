"""Semantic constraints for a complete, unfiltered v1 snapshot (gate 2)."""

from collections import Counter, defaultdict
from graphlib import CycleError, TopologicalSorter

from .physical import physical, stock
from .wire import operation_instance_id
from .validation import ValidationError, field_path


def resource_limits(view, row):
    """Resolve one wire resource to concurrent slots and optional cumulative output."""
    slots = row.get("capacity", 1)
    plant = view["plant"]
    if (view.get("protocol_version") == "1.0" and plant["planning_model"] == "flow_sequence"
            and plant.get("capacity_semantics") != "concurrent_v2" and "shift_quota" not in row and slots > 1):
        return 1, slots
    return slots, row.get("shift_quota")


def normalized_resources(view):
    for row in view["resources"]:
        slots, quota = resource_limits(view, row)
        yield {**row, "capacity": slots, "shift_quota": quota}


def catalog(operations):
    refs, by_definition = {}, defaultdict(list)
    for spec in operations:
        op = spec["operation_id"]
        key = spec.get("operation_instance_id") or operation_instance_id(op, spec.get("unit_id", ""), spec.get("visit_index", 1))
        if key in refs:
            raise ValueError(f"工序实例标识 {key} 重复")
        refs[key] = spec
        by_definition[op].append(spec)
    return refs, by_definition


def route_visits(unit, refs, by_definition, path="$.unit.route"):
    counts, seen, result = Counter(), set(), []
    descriptions = unit.get("operation_instances")
    if descriptions is not None and len(descriptions) != len(unit["route"]):
        raise ValidationError(path, "operation_instances 应与单件路线逐项对应")
    for position, token in enumerate(unit["route"]):
        detail = descriptions[position] if descriptions is not None else {}
        prototype = refs.get(token, {})
        op = detail.get("operation_id", prototype.get("operation_id", token))
        counts[op] += 1
        explicit_ref = token != op and token in refs
        candidates = by_definition.get(op, ())
        visit = detail.get("visit_index", prototype.get("visit_index", counts[op]) if explicit_ref else counts[op])
        uid = unit["unit_id"]
        matching = [s for s in candidates if s.get("visit_index", 1) == visit and s.get("unit_id", uid) == uid]
        spec = prototype if explicit_ref else (matching[0] if len(matching) == 1 else None)
        if spec is None and len(candidates) == 1 and candidates[0].get("unit_id", uid) == uid:
            spec = candidates[0]
        if not spec or spec["operation_id"] != op or detail.get("unit_id", uid) != uid:
            raise ValidationError(f"{path}[{position}]", f"单件 {uid} 的工序引用 {token} 不存在或不唯一")
        fallback = operation_instance_id(op, uid, visit)
        declared = spec.get("operation_instance_id") if spec.get("visit_index", 1) == visit else None
        iid = detail.get("operation_instance_id") or declared or fallback
        if token not in (op, iid) and not explicit_ref:
            raise ValidationError(f"{path}[{position}]", f"路线引用 {token} 与工序 {op} 不符")
        if iid in seen:
            raise ValidationError(f"{path}[{position}]", f"单件 {uid} 的工序实例标识 {iid} 重复")
        seen.add(iid)
        version = detail.get("route_version", unit.get("route_version", spec.get("route_version", "")))
        result.append((spec, dict(operation_id=op, operation_instance_id=iid, unit_id=uid,
                                  visit_index=visit, route_version=version)))
    return result


def _fail(path, message):
    raise ValidationError(path, message)


def _ids(rows, field, path):
    result = {}
    for i, row in enumerate(rows):
        key = row[field]
        if key in result:
            _fail(f"{path}[{i}].{field}", f"标识 {key} 重复")
        result[key] = row
    return result


def _ref(key, members, path):
    if key not in members:
        _fail(path, f"找不到引用的标识 {key}")


def _refs(row, field, members, path):
    for index, key in enumerate(row[field]):
        _ref(key, members, f"{path}.{field}[{index}]")


def _acyclic(predecessors, paths):
    try:
        tuple(TopologicalSorter(predecessors).static_order())
    except CycleError as exc:
        cycle = exc.args[1]
        _fail(paths[cycle[0]], "前序关系包含环路 " + " → ".join(cycle))


def _occupants(buf, path, units, seen):
    opening = "opening_occupants" if "opening_occupants" in buf else "occupants"
    if buf["initial_occupancy"] != len(buf[opening]):
        _fail(path + ".initial_occupancy", "期初数与期初清单不符")
    if buf.get("occupancy", len(buf["occupants"])) != len(buf["occupants"]):
        _fail(path + ".occupancy", "当前数与当前清单不符")
    for field, occupied in zip((opening, "occupants"), seen):
        _refs(buf, field, units, path)
        if len(buf[field]) > buf["capacity"]:
            _fail(path + "." + field, "在库数超过容量")
        if occupied.intersection(buf[field]):
            _fail(path + "." + field, "同一时点单件占用多个缓冲区")
        occupied.update(buf[field])


def _layout(snapshot, resources, units):
    nodes = {}
    paths = {}
    for i, res in enumerate(snapshot["resources"]):
        key = res["resource_id"]
        nodes[key], paths[key] = res["layout"], f"$.resources[{i}].layout"
    occupied = (set(), set())
    for i, buf in enumerate(snapshot["buffers"]):
        key, path = buf["buffer_id"], f"$.buffers[{i}]"
        if key in resources:
            _fail(path + ".buffer_id", "资源和缓冲区共享拓扑编码空间")
        nodes[key], paths[key] = buf, path
        for field in ("upstream_ids", "downstream_ids"):
            _refs(buf, field, resources, path)
        if not buf["upstream_ids"] or not buf["downstream_ids"]:
            _fail(path, "完整拓扑中的缓冲区必须有合法上下游")
        _occupants(buf, path, units, occupied)
    for key, node in nodes.items():
        for field, reverse in (("upstream_ids", "downstream_ids"), ("downstream_ids", "upstream_ids")):
            for i, other in enumerate(node[field]):
                path = f"{paths[key]}.{field}[{i}]"
                _ref(other, nodes, path)
                if key == other or key not in nodes[other][reverse]:
                    _fail(path, "相邻节点的反向连接缺失或形成自环")


def _process(snapshot, resources):
    proc = snapshot["processes"]
    try:
        refs, definitions = catalog(proc["operations"])
    except ValueError as exc:
        _fail("$.processes.operations", str(exc))
    ops = {**{op: min(rows, key=lambda r: r.get("visit_index", 1)) for op, rows in definitions.items()}, **refs}
    roles = {res["role"] for res in resources.values()} | resources.keys()
    roles.update(role for res in resources.values() for role in res.get("groups", ()))
    paths = {}
    for i, op in enumerate(proc["operations"]):
        at = f"$.processes.operations[{i}]"
        paths[op["operation_id"]] = at + ".predecessor_ids"
        _refs(op, "predecessor_ids", ops, at)
        _refs(op, "required_roles", roles, at)
        for rid in op["parameters"].get("resource_cycle_s", {}):
            _ref(rid, resources, field_path(at + ".parameters.resource_cycle_s", rid))
    _acyclic({op: row["predecessor_ids"] for op, row in ops.items()},
             {key: paths[row["operation_id"]] for key, row in ops.items()})
    for op in proc["sequence_setup"]:
        _ref(op, ops, field_path("$.processes.sequence_setup", op))
    for key, bound in proc["run_length_bounds"].items():
        path = field_path("$.processes.run_length_bounds", key)
        _ref(key, resources, path)
        if bound["minimum"] > bound["maximum"]:
            _fail(path + ".maximum", "长度上界小于下界")
    for i, cap in enumerate(proc["sliding_window_caps"]):
        if cap["limit"] > cap["window"]:
            _fail(f"$.processes.sliding_window_caps[{i}].limit", "窗口限量超过窗口大小")
    return ops


def _record(row, path, orders, ops, resources, units):
    _ref(row["order_id"], orders, path + ".order_id")
    _ref(row["operation_id"], ops, path + ".operation_id")
    if "resource_ids" in row:
        _refs(row, "resource_ids", resources, path)
    if "resource_id" in row:
        _ref(row["resource_id"], resources, path + ".resource_id")
    if "unit_id" in row:
        _ref(row["unit_id"], units, path + ".unit_id")
        if units[row["unit_id"]]["order_id"] != row["order_id"]:
            _fail(path + ".unit_id", "工单与单件所属工单不符")


def validate_topology(snapshot, *, require_business_evidence=True):
    """Check inter-record references after validation.validate('snapshot', snapshot)."""
    resources = _ids(snapshot["resources"], "resource_id", "$.resources")
    buffers = _ids(snapshot["buffers"], "buffer_id", "$.buffers")
    orders = _ids(snapshot["orders"], "order_id", "$.orders")
    units = _ids(snapshot["units"], "unit_id", "$.units")
    ops = _process(snapshot, resources)
    for field, members in (("resources", resources), ("orders", orders), ("processes.operations", ops)):
        if require_business_evidence and not members:
            _fail("$." + field, "验收需要至少一条真实工艺或生产记录")
    _layout(snapshot, resources, units)
    for i, res in enumerate(resources.values()):
        layout = res["layout"]
        if res.get("dimension", "equipment") != "equipment" or layout["upstream_ids"] or layout["downstream_ids"]:
            continue
        roles = {res["role"], res["resource_id"], *res.get("groups", [])}
        usable = any((not op["required_roles"] or roles.intersection(op["required_roles"]))
                     and set(op["required_capabilities"]) <= set(res.get("capabilities", []))
                     for op in ops.values())
        if not usable and (require_business_evidence or ops):
            _fail(f"$.resources[{i}].layout", "孤立工位也未被任何工序引用")
    definitions = catalog(snapshot["processes"]["operations"])
    for i, unit in enumerate(snapshot["units"]):
        path = f"$.units[{i}]"
        _ref(unit["order_id"], orders, path + ".order_id")
        route_visits(unit, *definitions, path + ".route")
    materials = snapshot["materials"]

    for i, row in enumerate(materials["requirements"]):
        path = f"$.materials.requirements[{i}]"
        _ref(row["operation_id"], ops, path + ".operation_id")
        if "order_id" in row:
            _ref(row["order_id"], orders, path + ".order_id")
    for field, ident in (("schedules", "allocation_id"), ("executions", "execution_id")):
        _ids(snapshot[field], ident, "$." + field)
        for i, row in enumerate(snapshot[field]):
            _record(row, f"$.{field}[{i}]", orders, ops, resources, units)
    for field in ("telemetry", "control"):
        for i, row in enumerate(snapshot[field]):
            _ref(row["resource_id"], resources, f"$.{field}[{i}].resource_id")
    events = snapshot.get("buffer_events", ())
    _ids(events, "event_id", "$.buffer_events")
    for i, row in enumerate(events):
        path = f"$.buffer_events[{i}]"
        _record(row, path, orders, ops, resources, units)
        _ref(row["buffer_id"], buffers, path + ".buffer_id")
        if row["plant_namespace"] != snapshot["plant"]["plant_namespace"]:
            _fail(path + ".plant_namespace", "缓冲事件与快照所属厂区不符")
    if snapshot["plant_namespace"] != snapshot["plant"]["plant_namespace"]:
        _fail("$.plant_namespace", "快照与所属厂区不符")
    stock(materials, orders, ops)
    physical(snapshot, units, resources, ops)
    if template := snapshot.get("conformance", {}).get("schedule"):
        _record(template, "$.conformance.schedule", orders, ops, resources, units)
    for key in snapshot["revisions"]:
        domain, _, identifier = key.partition(":")
        if domain in ("schedule", "execution", "order"):
            _ref(identifier, orders, field_path("$.revisions", key))
        elif domain in ("control", "telemetry"):
            _ref(identifier, resources, field_path("$.revisions", key))
