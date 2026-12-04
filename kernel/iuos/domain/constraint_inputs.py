"""Classify active typed inputs before model construction or certificate issuance."""

from collections import defaultdict
from types import MappingProxyType

from ._parameter_coverage import _matching_cycles, _projected_components
from .physical_coverage import discrete_fifo_buffers, physical_sources
from .assembly import assembly_mode, assembly_routes
from .rework import rework_coverage
from .material_coverage import material_sources
from .instances import instance_reference
from .discrete_extensions import discrete_active, discrete_issues
from .strategy_coverage import DISCRETE_EXTENSIONS
from .unit_isolation import held_slots, isolation_mismatches
from .constraint_routes import discrete_routes
from .flow_instances import ReentrantRoute, flow_task_index
from .flow_requirements import stage_operation
from .constraint_coverage import CONSTRAINT_COVERAGE, parameter_domains, supported_constraints


STRATEGY_STAGES = MappingProxyType({"discrete_job_shop": "discrete_cp_sat", "flow_sequence": "flow_cp_sat"})


def _discrete_rules(graph, sources):
    rules = graph.flow_rules
    for stage, table in rules.get("sequence_setup", {}).items():
        if any(change["duration_s"] or change.get("cost", 0) for targets in table.values() for change in targets.values()):
            sources["sequence_setup"].add(stage)
    # Each physical unit visits a particular stage at most once in protocol v1.
    # A run maximum at least the population cannot exclude a sequence.
    count = len(graph.units)
    for rid, bound in rules.get("run_length_bounds", {}).items():
        if bound["minimum"] > 1 or bound["maximum"] < count:
            sources["run_length_bounds"].add(rid)
    for rid, resource in graph.resources.items():
        if resource.max_run is not None and resource.max_run < count:
            sources["run_length_bounds"].add(rid)
    for cap in rules.get("sliding_window_caps", ()):
        if cap["window"] <= count and cap["limit"] < cap["window"]:
            sources["sliding_window_caps"].add(cap["option"])


def _flow_sources(graph, sources):
    flow = graph.planning.flow
    sources["unit_routing"].add(graph.plant_namespace)
    try:
        flow_task_index(dict(id=u.id, order=u.order, route=u.route, operation_instances=u.operation_instances) for u in flow.units)
    except ReentrantRoute as exc:
        sources["flow_reentry"].add(str(exc))
    except (ValueError, TypeError, KeyError) as exc:
        sources["ambiguous_operation_instance"].add(str(exc))
    for unit in flow.units:
        if len(set(unit.route)) < len(unit.route):
            sources["flow_reentry"].add(unit.id)
        if len(unit.route) > 1:
            sources["precedence"].add(unit.id)
    for key, buf in flow.inter_stage_buffers.items():
        sources["finite_buffer"].add(key)
        if buf.single_slot_fifo:
            sources["buffer_fifo_order" if buf.capacity == 1 else "buffer_resequence_policy"].add(key)
        if buf.min_lag_s:
            sources["min_lag"].add(key)
        if buf.intake_window_s or buf.intake_limit:
            sources["buffer_intake_window"].add(key)
            sources["sliding_window_caps"].add(key)
    sources["sequence_setup"].update(flow.sequence_setup)
    sources["run_length_bounds"].update(flow.run_length_bounds)
    sources["run_length_bounds"].update(rid for rid, line in flow.lines.items() if line.max_run is not None)
    sources["sliding_window_caps"].update(cap.option for cap in flow.sliding_window_caps)
    if flow.time_phased_materials:
        sources["time_phased_material"].add(graph.plant_namespace)
        for row in flow.time_phased_materials.requirements:
            if row.get("consume_at") == "end":
                sources["material_consume_at_end"].add(row["item"])
            if row.get("stage") != flow.stages[-1] and not assembly_mode(graph):
                sources["intermediate_material_issue"].add(row["item"])
            if row.get("order_id"):
                sources["order_scoped_material"].add(row["order_id"])


def _flow_operation(graph, process, op, sources):
    """Identify declared qualifications and transfer lags at every physical stage."""
    flow = graph.planning.flow
    name = op.operation_id
    if op.required_roles or op.required_capabilities:
        sources["flow_operation_assignment"].add(name)
    if op.min_lag_s:
        sources["flow_operation_lag"].add(name)
    incoming = {b.upstream: b.min_lag_s for b in flow.inter_stage_buffers.values() if b.downstream == name}
    definitions = {p.operation_instance_id: p.operation_id for p in process.operations}
    try:
        required = {definitions.get(instance_reference(process.operations, ref), ref) for ref in op.predecessor_ids}
    except ValueError:
        sources["ambiguous_operation_instance"].add(name)
        return
    for unit in flow.units:
        if name not in unit.route:
            continue
        predecessors = required.intersection(unit.route)
        at = unit.route.index(name)
        try:
            stage_operation(process.operations, name, unit.id, unit.operation_instances[at] if unit.operation_instances else {})
        except (ValueError, IndexError):
            sources["ambiguous_operation_instance"].add(name)
        if at:
            predecessors.add(unit.route[at - 1])
        if not assembly_mode(graph) and any(pred not in incoming for pred in predecessors):
            sources["flow_operation_precedence"].add(name)
            sources["operation_dag"].add(name)


def constraint_sources(graph, allow_tardiness=False):
    sources = defaultdict(set)
    fixed = held_slots(graph, "station") if graph.planning.flow else {}
    for kind in ("resource_assignment", "resource_non_overlap"):
        sources[kind].add(graph.plant_namespace)
    sources["soft_deadline" if allow_tardiness else "hard_deadline"].update(graph.orders)
    for rid, resource in graph.resources.items():
        if resource.unavailable_windows:
            sources["unavailable_windows"].add(rid)
        if resource.shift_quota is not None:
            sources["shift_quota"].add(rid)
        if resource.capacity - len(fixed.get(rid, ())) > 1:
            sources["multi_capacity_resource"].add(rid)
    if graph.planning.flow:
        for rid, line in graph.planning.flow.lines.items():
            if line.capacity - len(fixed.get(rid, ())) > 1:
                sources["multi_capacity_resource"].add(rid)
            if line.shift_quota is not None:
                sources["shift_quota"].add(rid)
    for record in (*graph.executions.values(), *graph.shared_executions):
        if record.assignment_locked():
            sources["execution_locks"].add(record.execution_id)
    for process in graph.processes.values():
        for op in process.operations:
            if op.predecessor_ids:
                sources["precedence"].add(op.operation_id)
            if op.min_lag_s:
                sources["min_lag"].add(op.operation_id)
            if graph.planning.flow:
                _flow_operation(graph, process, op, sources)
            else:
                sources["operation_dag"].add(op.operation_id)
    for buf in graph.planning.inter_stage_buffers:
        sources["finite_buffer"].add(buf.buffer_id)
        if buf.min_lag_s:
            sources["min_lag"].add(buf.buffer_id)
    physical_sources(graph, sources)
    material_sources(graph, sources)
    if graph.planning.flow is None:
        if not assembly_mode(graph):
            discrete_routes(graph, sources)
        sources["operation_dag"].add(graph.plant_namespace)
        _discrete_rules(graph, sources)
    else:
        _flow_sources(graph, sources)
    return {name: objects for name, objects in sources.items() if objects}


def _wait_anchor(graph, process, op):
    if assembly_mode(graph) and (any(b["operation_id"] == op.operation_id for b in graph.assemblies)
                                 or any(op.operation_id in u["route"][1:] for u in graph.units)):
        return True
    if op.predecessor_ids:
        return True
    flow = graph.planning.flow
    if flow:
        return (any(op.operation_id in u.route[1:] for u in flow.units)
                or any(b.downstream == op.operation_id for b in flow.inter_stage_buffers.values()))
    refs = {s for node in process.operations for s in (node.operation_id, node.operation_instance_id)}
    return any(b.downstream in (op.operation_id, op.operation_instance_id) and b.upstream in refs
               for b in graph.planning.inter_stage_buffers)


def _flow_wait_inputs(graph, sources, missing):
    flow = graph.planning.flow
    if not flow:
        return
    incoming = defaultdict(set)
    for zone in flow.inter_stage_buffers.values():
        incoming[zone.downstream].add(zone.upstream)
    bounded = {key for key, proc in graph.processes.items() if any("max_wait_s" in op.parameters for op in proc.operations)}
    for unit in flow.units:
        order = graph.orders.get(unit.order)
        if not (order and order.process_key in bounded) and not any("max_wait_s" in r for r in unit.operation_constraints):
            continue
        process = graph.processes.get(order.process_key) if order else None
        ops = process.operations if process else ()
        definitions = {op.operation_instance_id: op.operation_id for op in ops}
        for index, stage in enumerate(unit.route):
            rule = unit.operation_constraints[index] if unit.operation_constraints else {}
            try:
                op = stage_operation(ops, stage, unit.id, unit.operation_instances[index] if unit.operation_instances else {})
            except (ValueError, IndexError):
                missing["ambiguous_operation_instance"].add(f"{unit.id}/{stage}")
                continue
            limits = [p["max_wait_s"] for p in (rule, op.parameters if op else {}) if "max_wait_s" in p]
            if not limits:
                continue
            declared = {definitions.get(p, p) for p in op.predecessor_ids} if op else set()
            if index:
                declared.add(unit.route[index - 1])
            anchored = bool(incoming[stage]) and declared <= incoming[stage]
            if assembly_mode(graph):
                anchored = anchored or bool(declared) or any(b["operation_id"] == stage for b in graph.assemblies)
            target = sources if anchored and all(type(n) is int and n >= 0 for n in limits) else missing
            target.setdefault("max_wait_s", set()).add(f"{unit.id}/{stage}")


def _parameter_inputs(graph, stage, sources, missing):
    operations = parameter_domains(stage, "operation")
    extended = discrete_active(graph) and stage == "discrete_cp_sat"
    if extended:
        operations["resource_cycle_s"] = "resource_cycle_s"
    processes = parameter_domains(stage, "process")
    known_ops, known_process = parameter_domains(None, "operation"), parameter_domains(None, "process")

    def inspect(owner, allowed, subject, registered, process=None):
        for key in owner.parameters:
            if key not in allowed:
                if key in registered:
                    missing[registered[key]].add(subject)
                elif key in CONSTRAINT_COVERAGE:
                    missing[key].add(subject)
                else:
                    missing["unknown_parameter"].add(f"{subject}.{key}")
            elif key == "max_wait_s" and (type(owner.parameters[key]) is not int or owner.parameters[key] < 0
                                          or not _wait_anchor(graph, process, owner)):
                missing[key].add(subject)
            elif key == "min_lag_s" and (type(owner.parameters[key]) is not int or
                                         owner.min_lag_s != owner.parameters[key]):
                missing["min_lag"].add(subject)
            elif key == "resource_cycle_s" and not extended and not _matching_cycles(owner, graph.planning.flow):
                missing[allowed[key]].add(subject)
            elif key == "component_requirements" and not _projected_components(owner, graph):
                missing[allowed[key]].add(subject)
            elif stage not in CONSTRAINT_COVERAGE[allowed[key]].passthrough_stages:
                sources.setdefault(allowed[key], set()).add(subject)

    for process in graph.processes.values():
        inspect(process, processes, process.process_id, known_process)
        for op in process.operations:
            inspect(op, operations, op.operation_id, known_ops, process)


def classify_constraints(graph, stage, allow_tardiness=False, *, verify=False):
    sources = constraint_sources(graph, allow_tardiness)
    missing = defaultdict(set)
    for issue, uid in rework_coverage(graph, assembly_routes):
        missing[issue].add(uid)
    _parameter_inputs(graph, stage, sources, missing)
    _flow_wait_inputs(graph, sources, missing)
    if conflicts := isolation_mismatches(graph):
        missing["unit_hold_scrapped"].update(conflicts)
    for binding in graph.assemblies:
        if not binding.get("slots"):
            missing["assembly_kitting"].add(binding["parent_unit_id"])
        for link in (binding, *binding.get("slots", ())):
            for field in ("transfer_lag_s", "min_lag_s", "max_wait_s"):
                if field in link and (type(link[field]) is not int or link[field] < 0):
                    missing["assembly_kitting"].add(binding["parent_unit_id"])
    supported = supported_constraints(stage)
    if discrete_active(graph) and stage == "discrete_cp_sat":
        supported |= DISCRETE_EXTENSIONS
        for kind, names in discrete_issues(graph).items():
            missing[kind].update(names)
    from .slot_flow import explicit_flow
    if stage == "flow_cp_sat" and explicit_flow(graph):
        supported = supported | {"multi_capacity_resource"}
    if verify:
        supported &= supported_constraints("independent_verifier")
    for kind in sources.keys() - supported:
        missing[kind].update(sources[kind])
    for i, row in enumerate(graph.constraints):
        # Untyped descriptors cannot substitute for the input consumed by a model.
        kind = row.get("kind") or row.get("type") or row.get("constraint") or next(iter(row), "unknown")
        subject = row.get("object_id") or row.get("operation_id") or row.get("id") or f"constraints[{i}]"
        missing[str(kind)].add(str(subject))
    if graph.planning.flow and (graph.planning.inter_stage_buffers or graph.planning.time_phased_materials.requirements):
        missing["mixed_input"].add(graph.plant_namespace)
    if graph.planning.flow:
        for name, buf in graph.planning.flow.inter_stage_buffers.items():
            if buf.intake_limit and buf.intake_window_s <= 0:
                missing["buffer_intake_window"].add(name)
    return tuple(sorted(sources)), {k: tuple(sorted(v)) for k, v in sorted(missing.items())}


def unsupported_constraints(graph):
    stage = "flow_cp_sat" if graph.planning.flow is not None else "discrete_cp_sat"
    return classify_constraints(graph, stage)[1]
