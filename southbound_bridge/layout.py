"""Project real routing and buffer relationships into the wire topology."""

from collections import defaultdict
from graphlib import TopologicalSorter
import json

from iuos.domain import canonical_json
from iuos.domain.flow_requirements import shift_operations, stage_operation
from iuos.adapters.southbound_records import trim_identity


def plain(value):
    return json.loads(canonical_json(value))


def _resource_rows(graph):
    return {key: {"resource_id": key, "role": node.role, "dimension": node.dimension.value,
                  "groups": list(node.groups), "capabilities": sorted(node.capabilities),
                  "capacity": node.capacity, "shift_quota": node.shift_quota,
                  "state": node.state.value, "metrics": dict(node.metrics),
                  "telemetry_required": node.telemetry_required,
                  "unavailable_windows": [list(w) for w in node.unavailable_windows]}
            for key, node in graph.resources.items()}


def _attach_layout(rows, stages, zones, links):
    upstream, downstream = defaultdict(set), defaultdict(set)
    lanes = defaultdict(int)
    for left, right in links:
        if left != right:
            upstream[right].add(left)
            downstream[left].add(right)
    for rid, row in sorted(rows.items()):
        zone, stage = zones[rid], stages[rid]
        row["layout"] = dict(zone=zone, stage_order=stage, lane_index=lanes[stage],
                             upstream_ids=sorted(upstream[rid]), downstream_ids=sorted(downstream[rid]))
        lanes[stage] += 1


def _flow_materials(flow):
    data = plain(flow.time_phased_materials) if flow.time_phased_materials else dict(requirements=[], supplies=[])
    for row in data["requirements"]:
        row["operation_id"] = row.pop("stage")
    for row in data["supplies"]:
        row.pop("available_at", None)  # Native clock lacks a date. available_s includes calendar normalization.
    return data


def _flow_unit_row(unit, operations, opening):
    route = []
    for pos, stage in enumerate(unit.route):
        binding = unit.operation_instances[pos] if unit.operation_instances else {}
        op = stage_operation(operations, stage, unit.id, binding)
        route.append(str(op.operation_instance_id) if op and op.unit_id else stage)
    return dict(unit_id=unit.id, order_id=unit.order, route=route, attributes=dict(unit.attributes),
                status=unit.status, current_position=plain(unit.current_position),
                options=list(unit.options), initial_state=opening.get(unit.id, "raw"),
                **({"operation_instances": plain(unit.operation_instances)} if unit.operation_instances else {}))


def flow_layout(graph):
    flow = graph.planning.flow
    rows = _resource_rows(graph)
    groups = {stage: sorted(key for key, line in flow.lines.items() if line.stage == stage) for stage in flow.stages}
    for rid, line in flow.lines.items():
        rows[rid]["initial_setup"] = line.initial_setup
        if line.max_run is not None:
            rows[rid]["max_run"] = line.max_run
    buffers, links, operations = [], [], []
    names = {"WP": "WBS", "PA": "PBS"}
    opening = {}
    for key, spec in flow.inter_stage_buffers.items():
        bid = names.get(key, key)
        up, down = groups[spec.upstream], groups[spec.downstream]
        occupants = sorted(u.id for u in flow.units if u.route and u.route[0] == spec.downstream)
        opening.update({uid: bid for uid in occupants})
        buffers.append(dict(buffer_id=bid, upstream_ids=up, downstream_ids=down, capacity=spec.capacity,
                            min_lag_s=spec.min_lag_s, initial_occupancy=spec.opening, occupants=occupants,
                            intake_window_s=spec.intake_window_s, intake_limit=spec.intake_limit))
        if spec.kind or spec.resequence_policy:
            buffers[-1].update(kind=spec.kind, resequence_policy=dict(spec.resequence_policy))
        links.extend((rid, bid) for rid in up)
        links.extend((bid, rid) for rid in down)
    catalog = {op.operation_instance_id: op for proc in graph.processes.values() for op in proc.operations}
    definitions = tuple(catalog.values()) or shift_operations(flow)
    for op in definitions:
        row = trim_identity(plain(op), op)
        row.pop("duration_min")
        row.pop("name")
        operations.append({**row, "duration_s": op.processing_s})
    zones = {rid: node.role for rid, node in graph.resources.items()}
    _attach_layout(rows, {rid: flow.stages.index(role) for rid, role in zones.items()}, zones, links)
    units = [_flow_unit_row(u, definitions, opening) for u in flow.units]
    changes = {stage: {before: {after: dict(duration_s=c.seconds, cost=c.cost) for after, c in table.items()}
                       for before, table in matrix.items()} for stage, matrix in flow.sequence_setup.items()}
    processes = dict(operations=operations, sequence_setup=changes, run_length_bounds=plain(flow.run_length_bounds),
                     sliding_window_caps=plain(flow.sliding_window_caps))
    return list(rows.values()), buffers, units, processes, _flow_materials(flow)


def _discrete_ops(graph):
    ops = {}
    for process in graph.processes.values():
        for op in process.operations:
            if op.operation_instance_id in ops and ops[op.operation_instance_id] != op:
                raise ValueError(f"不同 BOM 的工艺编码冲突 {op.operation_id}")
            ops[op.operation_instance_id] = op
    edges = {key: op.predecessor_ids for key, op in ops.items()}
    ranks = {}
    for key in TopologicalSorter(edges).static_order():
        ranks[key] = 1 + max((ranks[pred] for pred in edges[key]), default=-1)
    candidates = {key: [rid for rid, node in graph.resources.items()
                         if (not op.required_roles or any(node.matches_role(r) for r in op.required_roles))
                         and node.capabilities.issuperset(op.required_capabilities)] for key, op in ops.items()}
    return ops, ranks, candidates


def discrete_layout(graph, configured_buffers):
    ops, ranks, candidates = _discrete_ops(graph)
    rows = _resource_rows(graph)
    links = {(a, b) for key, op in ops.items() for pred in op.predecessor_ids
             for a in candidates[pred] for b in candidates[key]}
    buffers = [plain(item) for item in configured_buffers]
    for buf in buffers:
        bid = buf["buffer_id"]
        for left in buf["upstream_ids"]:
            for right in buf["downstream_ids"]:
                links.discard((left, right))
                links.update(((left, bid), (bid, right)))
    stage = {rid: min((ranks[key] for key, ids in candidates.items() if rid in ids), default=0) for rid in rows}
    _attach_layout(rows, stage, {rid: graph.resources[rid].role for rid in rows}, links)
    operation_rows = [{**trim_identity(plain(op), op), "duration_s": op.processing_s} for op in ops.values()]
    for op in operation_rows:
        op.pop("duration_min")
    processes = dict(operations=operation_rows, sequence_setup={}, run_length_bounds={}, sliding_window_caps=[])
    units = []
    for order in graph.orders.values():
        route = [str(op.operation_instance_id) for op in graph.processes[order.process_key].operations]
        operation_units = sorted({op.unit_id for op in graph.processes[order.process_key].operations if op.unit_id})
        unit_ids = operation_units or [f"{order.order_id}/{i + 1}" for i in range(order.quantity)]
        for uid in unit_ids:
            units.append(dict(unit_id=uid, order_id=order.order_id,
                              route=route, attributes={"item": order.item_id}, options=[], initial_state="released"))
    return list(rows.values()), buffers, units, processes, plain(graph.planning.time_phased_materials)
