"""Resolve operation constraints for each physical visit in a single-pass flow."""

from dataclasses import replace

from .flow import model_input
from .flow_instances import route_index
from .models import OperationSpec


def shift_operations(flow):
    """Expand a native shift's stage sequence and line cycle table into its process catalog."""
    operations = []
    for index, stage in enumerate(flow.stages):
        cycles = {rid: line.cycle_s for rid, line in flow.lines.items() if line.stage == stage}
        if not cycles:
            raise ValueError(f"Flow stage {stage} has no line")
        base = OperationSpec(stage, stage, duration_s=min(cycles.values()), required_roles=(stage,),
                             predecessor_ids=flow.stages[max(0, index - 1):index],
                             parameters={"resource_cycle_s": cycles})
        operations.extend(_stage_constraints(base, flow.units))
    return tuple(operations)


def _stage_constraints(base, units):
    variants = {}
    for unit in units:
        if base.operation_id in unit.route:
            at = unit.route.index(base.operation_id)
            rules = unit.operation_constraints[at] if unit.operation_constraints else {}
            parameters = dict(base.parameters)
            if "max_wait_s" in rules:
                parameters["max_wait_s"] = rules["max_wait_s"]
            roles = rules.get("required_roles", base.required_roles)
            variants[unit.id] = replace(base, min_lag_s=rules.get("min_lag_s", 0), required_roles=roles,
                                        required_capabilities=rules.get("required_capabilities", ()), parameters=parameters)
    if not variants:
        return [base]
    first = next(iter(variants.values()))
    if all(op == first for op in variants.values()):
        return [first]
    return [base, *(replace(op, unit_id=uid) for uid, op in variants.items() if op != base)]


def visit_requirements(unit, stage, identifier=None, *, index=None):
    rows = unit.get("operation_constraints")
    if not rows:
        return {}
    at = route_index(unit, stage, identifier) if index is None else index
    if at is None:
        raise ValueError(f"Stage {stage} is outside the route for {unit['id']}")
    return rows[at]


def line_qualified(name, line, requirements):
    roles = set(requirements.get("required_roles", ()))
    names = {name, line["stage"], *line.get("groups", ())}
    return (len(roles) <= 1 and roles <= names
            and set(requirements.get("required_capabilities", ())).issubset(line["capabilities"]))


def stage_operation(operations, stage, uid, binding):
    choices = [op for op in operations if op.operation_id == stage and op.unit_id in ("", uid)]
    if len(choices) > 1:
        ident = binding.get("operation_instance_id")
        exact = [op for op in choices if op.operation_instance_id == ident]
        matching = [op for op in choices if op.visit_index == binding.get("visit_index", 1)]
        choices = exact or [op for op in matching if op.unit_id == uid] or matching
        if len(choices) != 1:
            raise ValueError(f"Ambiguous flow operation for {uid}/{stage}")
    return choices[0] if choices else None


def _bind_requirements(unit, operations):
    bound = []
    instances = unit.get("operation_instances", ())
    for index, stage in enumerate(unit["route"]):
        op = stage_operation(operations, stage, unit["id"], instances[index] if instances else {})
        rules = visit_requirements(unit, stage, index=index)
        if op is not None:
            waits = [r["max_wait_s"] for r in (rules, op.parameters) if "max_wait_s" in r]
            prior_lag = rules.get("predecessor_min_lag_s", 0)
            rules = dict(rules, required_roles=sorted(set(rules.get("required_roles", ())) | set(op.required_roles)),
                         required_capabilities=sorted(set(rules.get("required_capabilities", ())) | op.required_capabilities),
                         min_lag_s=max(op.min_lag_s, rules.get("min_lag_s", 0)))
            if waits:
                rules["max_wait_s"] = min(waits)
                if index == 0:
                    refs = set(op.predecessor_ids)
                    previous = [p.min_lag_s for p in operations if p.operation_instance_id in refs
                                or p.operation_id in refs and p.unit_id in ("", unit["id"])]
                    rules["predecessor_min_lag_s"] = max([prior_lag, *previous])
        bound.append(rules)
    return dict(unit, operation_constraints=bound)


def model_for_graph(source, graph):
    """Native graphs may carry operation restrictions outside the shift projection."""
    scene = model_input(source)
    units = []
    physical = {row["unit_id"]: row for row in graph.units}
    for unit in scene["units"]:
        observed = physical.get(unit["id"])
        if observed and observed["status"] != "normal":
            unit = dict(unit, status=observed["status"], current_position=observed.get("current_position"))
        order = graph.orders.get(unit["order"])
        process = graph.processes.get(order.process_key) if order else None
        units.append(_bind_requirements(unit, process.operations) if process and process.operations else unit)
    from .slot_flow import slot_model
    return dict(scene, units=units, **slot_model(graph))
