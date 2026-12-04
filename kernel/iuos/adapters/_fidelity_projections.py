"""Audit the scheduling projections as well as the retained protocol constraint records."""

from collections import Counter
from dataclasses import asdict
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

from iuos.domain import canonical_json
from iuos.domain.instances import default_instance_id, instance_reference
from iuos.domain.rework import declared_route, routed_units, REPAIR_STATES
from ._fidelity_operations import operation, routed


def _projected_stock(view, supplies, flow):
    demands = [r for r in view["materials"]["requirements"] if r["quantity"]]
    active = [s for s in supplies if s["available"] and s["warehouse_kind"] == "source"]
    requirements = []
    for row in demands:
        warehouses = sorted(row["allowed_warehouse_ids"])
        wh = warehouses[0] if len(warehouses) == 1 else ""
        lock = any(x.get("requires_warehouse_lock", False) for x in (view["plant"], view["materials"], row))
        common = dict(stage=row["operation_id"], consume_at=row.get("consume_at", "start"), allowed_warehouse_ids=warehouses,
                      demand_id=row["demand_id"], requires_warehouse_lock=lock)
        if flow:
            scope = {dest: row[src] for src, dest in (("order_id", "order_id"), ("option_code", "option")) if src in row}
            requirements.append(dict(**scope, **common, item=row["item_id"], item_id=row["item_id"], quantity=row["quantity"]))
        else:
            counts = {row["order_id"]: 1} if "option_code" not in row else Counter(
                u["order_id"] for u in view["units"] if u["unit_kind"] == "primary" and row["operation_id"] in u["route"]
                and u["order_id"] == row.get("order_id", u["order_id"]) and row["option_code"] in u["options"])
            requirements.extend(dict(**common, order_id=oid, item=row["item_id"], warehouse=wh, quantity=count * row["quantity"],
                                     option_code=row.get("option_code", ""))
                                for oid, count in counts.items())
    receipts = []
    clocks = {}
    if flow:
        zone = ZoneInfo(view["plant"]["plant_timezone"])
        clocks = {r["supply_id"]: datetime.fromisoformat(r["available_at"]).astimezone(zone)
                  for r in view["materials"]["supplies"]}
    for row in active:
        item, sec = row["item_id"], row["available_s"]
        warehouse = row["warehouse_id"]
        balance = dict(id=row["supply_id"], quantity=row["available"], source_doc=row["source_doc"], warehouse_id=warehouse,
                       order_id=row.get("order_id", ""), operation_id=row.get("operation_id", ""),
                       requires_warehouse_lock=row.get("requires_warehouse_lock", False))
        if flow:
            at = clocks[row["supply_id"]]
            receipts.append(dict(**balance, item=item, item_id=item, available_s=sec,
                                 available_at=at.time().isoformat(), available_timestamp=at.astimezone(UTC).isoformat(timespec="seconds")))
        else:
            receipts.append(dict(**balance, item=item, warehouse=warehouse, available_s=sec))
    return dict(requirements=sorted(requirements, key=canonical_json), supplies=sorted(receipts, key=canonical_json))


def _source_buffers(view, flow):
    ops = view["processes"]["operations"]
    catalog = {op["operation_instance_id"]: op["operation_id"] for op in ops if op.get("operation_instance_id")}
    assembly = bool(view["assemblies"] or routed_units(view["units"], flow, catalog))
    endpoints = {}
    for row in view["resources"]:
        names = {row["role"], row["resource_id"], *row.get("groups", ())}
        caps = set(row.get("capabilities", ()))
        endpoints[row["resource_id"]] = {op["operation_id"] for op in ops if names.intersection(op["required_roles"])
                                         and caps.issuperset(op["required_capabilities"])}
        if flow:
            endpoints[row["resource_id"]] = {row["role"]}
    result = {}
    for row in view["buffers"]:
        data = dict(capacity=row["capacity"], initial_occupancy=row["initial_occupancy"], min_lag_s=row["min_lag_s"])
        for direction in ("upstream", "downstream"):
            stage, = set().union(*(endpoints[rid] for rid in row[direction + "_ids"]))
            data[direction] = stage
            if flow and assembly:
                data[direction + "_ids"] = sorted(row[direction + "_ids"])
        data.update(kind=row["kind"], resequence_policy=row["resequence_policy"], intake_limit=row.get("intake_limit", 0),
                    intake_window_s=row.get("intake_window_s", 0))
        if flow:
            policy = row["resequence_policy"]
            data["single_slot_fifo"] = (row["capacity"] == 1 and row["kind"] == "fifo_lane"
                                        and not (policy["allow_resequence"] or policy["max_swap_window"]))
            times = {u["unit_id"]: u["entered_at"] for lane in row["lanes"] for u in lane["units"]}
            origin = datetime.fromisoformat(view["plant"]["shift_start"]).astimezone(UTC)
            data["opening_entries_s"] = {
                uid: int((datetime.fromisoformat(times[uid]).astimezone(UTC) - origin).total_seconds()) if times.get(uid) else None
                for uid in row.get("opening_occupants", row["occupants"])}
        result[row["buffer_id"]] = data
    return result


def _source_unit(unit, definitions, assembly=False):
    uid = unit["unit_id"]
    index = {op.get("operation_instance_id") or default_instance_id(op["operation_id"], op.get("unit_id", ""),
             op.get("visit_index", 1)): op for op in definitions}
    bindings = unit.get("operation_instances")
    counts = Counter()
    visits = []
    constraints = []
    explicit = bool(assembly or bindings or unit.get("route_version"))
    for position, ref in enumerate(unit["route"]):
        binding = bindings[position] if bindings is not None else {}
        stage = binding.get("operation_id", ref)
        choices = [op for op in definitions if op["operation_id"] == stage]
        spec = index.get(ref) or index.get(binding.get("operation_instance_id"))
        if spec is None:
            spec = next((op for op in choices if op.get("visit_index", 1) == counts[stage] + 1), None)
        if spec is None and len(choices) == 1:
            spec = choices[0]
        if not spec:
            raise ValueError(f"Missing visit definition for {ref}")
        stage = spec["operation_id"]
        constraints.append(dict(min_lag_s=spec["min_lag_s"], required_roles=sorted(spec["required_roles"]),
                                required_capabilities=sorted(spec["required_capabilities"])))
        if "max_wait_s" in spec["parameters"]:
            constraints[-1]["max_wait_s"] = spec["parameters"]["max_wait_s"]
            if not position and spec["predecessor_ids"]:
                refs = spec["predecessor_ids"]
                constraints[-1]["predecessor_min_lag_s"] = max(
                    (r["min_lag_s"] for key, r in index.items() if r.get("unit_id", "") in ("", uid)
                     and (key in refs or r["operation_id"] in refs)), default=0)
        counts[stage] += 1
        number = binding.get("visit_index", max(spec.get("visit_index", 1), counts[stage]))
        version = binding.get("route_version", unit.get("route_version", spec.get("route_version", "")))
        base_id = default_instance_id(stage, spec.get("unit_id", ""), spec.get("visit_index", 1))
        custom = spec.get("operation_instance_id", base_id) != base_id
        identifier = binding.get("operation_instance_id") or (spec["operation_instance_id"] if custom else
                                                             default_instance_id(stage, uid, number))
        explicit |= bool(custom or number != 1 or version or spec.get("unit_id"))
        visits.append(dict(operation_id=stage, unit_id=uid, operation_instance_id=identifier,
                           visit_index=number, route_version=version))
    if assembly:
        specs = {row["operation_instance_id"]: row for row in map(operation, definitions)}
        evaluated, _ = routed(specs, unit)
        for ref, rules, op in zip(unit["route"], constraints, evaluated.values(), strict=True):
            rules["predecessor_ids"] = op["predecessor_ids"]
            if bindings or ref != op["operation_id"]:
                rules["declared_visit"] = True
            if "resource_cycle_s" in op["parameters"]:
                rules["resource_cycle_s"] = op["parameters"]["resource_cycle_s"]
    if unit["status"] in REPAIR_STATES and not declared_route(unit, (k for k, r in index.items() if k != r["operation_id"])):
        explicit = False
    return dict(order=unit["order_id"], route=[v["operation_id"] for v in visits], operation_instances=visits if explicit else (),
                unit_kind=unit["unit_kind"], parent_unit_id=unit.get("parent_unit_id"),
                attributes=unit["attributes"], options=sorted(unit["options"]), operation_constraints=constraints,
                status=unit["status"], current_position=unit["current_position"])


def _source_flow(view):
    rules = view["processes"]
    stages = {op["operation_id"]: op for op in rules["operations"]}
    catalog = {op["operation_instance_id"]: op["operation_id"] for op in rules["operations"] if op.get("operation_instance_id")}
    assembly = bool(view["assemblies"] or routed_units(view["units"], True, catalog))
    units = {u["unit_id"]: _source_unit(u, rules["operations"], assembly) for u in view["units"]}
    lines, bounds = {}, dict(rules["run_length_bounds"])
    for row in view["resources"]:
        stage, rid = row["role"], row["resource_id"]
        op = stages[stage]
        cycles = op["parameters"].get("resource_cycle_s", {})
        lines[rid] = dict(stage=stage, cycle_s=cycles.get(rid, op["duration_s"]), capacity=row.get("capacity", 1),
                          initial_setup=row.get("initial_setup", ""), capabilities=sorted(row.get("capabilities", ())),
                          max_run=row.get("max_run"), shift_quota=row.get("shift_quota"), groups=sorted(row.get("groups", ())))
        if row.get("max_run") is not None:
            constraint = bounds.get(rid, {})
            bounds[rid] = dict(minimum=constraint.get("minimum", 1),
                               maximum=min(row["max_run"], constraint.get("maximum", row["max_run"])))
    setup = {stage: {a: {b: {"cost": 0, **change} for b, change in targets.items()} for a, targets in table.items()}
             for stage, table in rules["sequence_setup"].items()}
    plant = view["plant"]
    origin = datetime.fromisoformat(plant["shift_start"]).astimezone(UTC)
    orders = []
    for r in view["orders"]:
        due = int((datetime.fromisoformat(r["due_at"]) - origin).total_seconds()) if "due_at" in r else r["due_s"]
        orders.append(dict(id=r["order_id"], quantity=r["quantity"], due_s=due, tardiness_weight=r["tardiness_weight"]))
    return dict(lines=lines, stages=sorted(stages), inverted_edges=[], units=units, sequence_setup=setup,
                origin=origin.isoformat(), timezone=plant["plant_timezone"], horizon_s=plant["horizon_s"],
                orders=sorted(orders, key=canonical_json),
                run_length_bounds=bounds, sliding_window_caps=sorted(rules["sliding_window_caps"], key=canonical_json))


def source_projection(view, supplies):
    flow = view["plant"]["planning_model"] == "flow_sequence"
    return dict(buffers=_source_buffers(view, flow), materials=_projected_stock(view, supplies, flow),
                flow=_source_flow(view) if flow else None)


def _graph_stock(planning):
    if flow := planning.flow:
        stock = flow.time_phased_materials
        issues = list(stock.requirements) if stock else []
        receipts = list(stock.supplies) if stock else []
    else:
        stock = planning.time_phased_materials
        issues = [dict(order_id=r.order_id, stage=r.operation_id, item=r.item, warehouse=r.warehouse,
                       consume_at=r.consume_at, quantity=r.quantity, allowed_warehouse_ids=r.allowed_warehouse_ids,
                       option_code=r.option_code, demand_id=r.demand_id, requires_warehouse_lock=r.requires_warehouse_lock)
                  for r in stock.requirements]
        receipts = [asdict(row) for row in stock.supplies]
    return dict(requirements=sorted(issues, key=canonical_json), supplies=sorted(receipts, key=canonical_json))


def _graph_flow(graph):
    flow = graph.planning.flow
    setup = {stage: {a: {b: dict(duration_s=pair.seconds, cost=pair.cost) for b, pair in targets.items()}
                     for a, targets in sources.items()} for stage, sources in flow.sequence_setup.items()}
    lines = {rid: {**asdict(line), "capabilities": sorted(line.capabilities)} for rid, line in flow.lines.items()}
    units = {u.id: dict(order=u.order, route=u.route, attributes=u.attributes, options=sorted(u.options),
                        unit_kind=u.unit_kind, parent_unit_id=u.parent_unit_id,
                        status=u.status, current_position=u.current_position,
                        operation_instances=u.operation_instances, operation_constraints=u.operation_constraints) for u in flow.units}
    rank = {stage: i for i, stage in enumerate(flow.stages)}
    inverted = set()
    for proc in graph.processes.values():
        catalog = {op.operation_instance_id: op.operation_id for op in proc.operations}
        repeated = {stage for stage, count in Counter(catalog.values()).items() if count > 1}
        for op in proc.operations:
            for ref in op.predecessor_ids:
                stage = catalog[instance_reference(proc.operations, ref)]
                if stage not in repeated and op.operation_id not in repeated and rank[stage] >= rank[op.operation_id]:
                    inverted.add((ref, op.operation_instance_id))
    origin = datetime.combine(date.fromisoformat(flow.date), time.fromisoformat(flow.shift_start), ZoneInfo(flow.timezone))
    return dict(lines=lines, units=units, stages=sorted(flow.stages), inverted_edges=sorted(inverted), sequence_setup=setup,
                origin=origin.astimezone(UTC).isoformat(), timezone=flow.timezone, horizon_s=flow.horizon_s,
                orders=sorted(flow.orders, key=canonical_json),
                run_length_bounds={rid: asdict(rule) for rid, rule in flow.run_length_bounds.items()},
                sliding_window_caps=sorted((asdict(r) for r in flow.sliding_window_caps), key=canonical_json))


def graph_projection(graph):
    spec = graph.planning
    if flow := spec.flow:
        buffers = {key: dict(capacity=b.capacity, initial_occupancy=b.opening, min_lag_s=b.min_lag_s, upstream=b.upstream,
                             downstream=b.downstream, intake_limit=b.intake_limit, intake_window_s=b.intake_window_s,
                             single_slot_fifo=b.single_slot_fifo, kind=b.kind, resequence_policy=b.resequence_policy,
                             opening_entries_s=b.opening_entries_s,
                             **({"upstream_ids": sorted(b.upstream_ids), "downstream_ids": sorted(b.downstream_ids)}
                                if b.upstream_ids or b.downstream_ids else {}))
                   for key, b in flow.inter_stage_buffers.items()}
    else:
        buffers = {b.buffer_id: dict(capacity=b.capacity, initial_occupancy=b.initial_occupancy, min_lag_s=b.min_lag_s,
                                     upstream=b.upstream, downstream=b.downstream, kind=b.kind, resequence_policy=b.resequence_policy,
                                     intake_limit=b.intake_limit, intake_window_s=b.intake_window_s) for b in spec.inter_stage_buffers}
    return dict(buffers=buffers, materials=_graph_stock(spec), flow=_graph_flow(graph) if flow else None)
