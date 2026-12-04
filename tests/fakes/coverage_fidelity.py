"""Single-field translation faults for the K0.3 physical and operation projections."""

from dataclasses import replace

from tests.fakes.coverage_cases import FLOW, assembly, cut, materials, stamp


def fidelity_view(model):
    v = cut(model, 1)
    materials(v, by_order=True)
    v["materials"]["requirements"][0]["consume_at"] = "end"
    v["materials"]["supplies"][0].update(operation_id="finish", order_id="ORDER-A")
    v["buffers"][0].update(intake_window_s=120, intake_limit=1, kind="soak_rack")
    v["units"][0]["current_position"] = dict(kind="station", ref_id="machine-finish", lane_id=None, position_index=None)
    assembly(v, ready=True)
    op = v["processes"]["operations"][-1]
    op["parameters"]["max_wait_s"] = 1
    op["min_lag_s"] = 75
    if model != FLOW:
        op["parameters"]["resource_cycle_s"] = {"machine-finish": 25}
    return v


def _material_faults(graph, spec, store):
    flow = spec.flow
    demand, = store.requirements
    supply, = store.supplies
    for member, row, deleted in (
            ("requirements", demand, dict(consume_at="start", allowed_warehouse_ids=(), order_id="")),
            ("supplies", supply, dict(order_id="", operation_id="", warehouse_id=""))):
        for field, default in deleted.items():
            damaged = {k: v for k, v in row.items() if k != field} if flow else replace(row, **{field: default})
            stock = replace(store, **{member: (damaged,)})
            changed = replace(spec, flow=replace(flow, time_phased_materials=stock)) if flow else replace(spec, time_phased_materials=stock)
            yield field, replace(graph, planning=changed)


def fidelity_faults(graph):
    spec, flow = graph.planning, graph.planning.flow
    yield from _material_faults(graph, spec, (flow or spec).time_phased_materials)
    zones = flow.inter_stage_buffers if flow else spec.inter_stage_buffers
    buf = zones["queue"] if flow else zones[0]
    for key, default in (("intake_window_s", 0), ("intake_limit", 0), ("kind", ""), ("resequence_policy", {})):
        zone = replace(buf, **{key: default})
        changed = replace(spec, flow=replace(flow, inter_stage_buffers={"queue": zone})) if flow else replace(spec, inter_stage_buffers=(zone,))
        yield key, replace(graph, planning=changed)
    yield "current_position", replace(graph, units=[{**u, "current_position": None} for u in graph.units])
    yield "assemblies", replace(graph, assemblies=())
    pid, process = next(iter(graph.processes.items()))
    for key in process.operations[-1].parameters:
        last = process.operations[-1]
        altered = replace(last, parameters={k: v for k, v in last.parameters.items() if k != key})
        proc = replace(process, operations=(*process.operations[:-1], altered))
        yield key, replace(graph, processes={pid: proc})
    if flow:
        unit = next(u for u in flow.units if u.unit_kind == "primary")
        for key in ("min_lag_s", "required_roles", "required_capabilities"):
            cuts = [dict(row) for row in unit.operation_constraints]
            del cuts[-1][key]
            changed = replace(unit, operation_constraints=cuts)
            units = tuple(changed if u.id == unit.id else u for u in flow.units)
            yield key, replace(graph, planning=replace(spec, flow=replace(flow, units=units)))


def registry_cut(model):
    v = fidelity_view(model)
    v["assemblies"][0]["slots"][0]["binding_policy"] = "rebindable"
    op = v["processes"]["operations"][-1]
    op["parameters"].update(resource_cycle_s={"machine-finish": 37}, probe_rule=3, FeedRate=5)
    v["orders"][0]["process_parameters"] = {"component_requirements": [
        dict(operation_id="form", item="RESIN", quantity=1, output_qty=1)]}
    r = v["resources"][0]
    r.update(capacity=2, shift_quota=4, unavailable_windows=[[stamp(v, 140), stamp(v, 200)]])
    v["processes"]["sequence_setup"]["form"] = {"type": {"type": dict(duration_s=10, cost=1)}}
    v["processes"]["run_length_bounds"] = {"machine-form": dict(minimum=1, maximum=2)}
    v["processes"]["sliding_window_caps"] = [dict(window=2, option="coat", limit=1)]
    demand = v["materials"]["requirements"][0]
    demand["operation_id"] = "form"
    v["materials"]["requirements"].append(dict(demand, demand_id="two-pools", allowed_warehouse_ids=["line-side", "reserve"]))
    v["units"][0]["status"] = "hold"
    v["executions"] = [dict(execution_id="as-built", state="completed", operation_id="form", order_id="ORDER-A",
                            unit_id=v["units"][0]["unit_id"], resource_id="machine-form", completed_quantity=1,
                            actual_starts_at=stamp(v, 0), actual_ends_at=stamp(v, 60))]
    return v


def _drop(record, key):
    return {k: value for k, value in record.items() if k != key}


def registry_faults(g):
    """Give each domain a source field whose loss cannot be hidden in translated metadata."""
    rid = "machine-form"
    for domains, field, blank in ((("resource_non_overlap", "multi_capacity_resource"), "capacity", 1),
                                  (("shift_quota",), "shift_quota", None), (("unavailable_windows",), "unavailable_windows", ())):
        resource = replace(g.resources[rid], **{field: blank})
        yield domains, field, replace(g, resources={**g.resources, rid: resource})
    pid, p = next(iter(g.processes.items()))
    idx = next(i for i, op in enumerate(p.operations) if op.operation_id == "finish")
    def change_op(**kwargs):
        ops = list(p.operations)
        ops[idx] = replace(ops[idx], **kwargs)
        return replace(g, processes={pid: replace(p, operations=ops)})
    for domains, field, blank in ((("precedence", "operation_dag", "flow_operation_precedence"), "predecessor_ids", ()),
                                  (("resource_assignment", "flow_operation_assignment"), "required_roles", ()),
                                  (("min_lag", "flow_operation_lag"), "min_lag_s", 0)):
        yield domains, field, change_op(**{field: blank})
    for name, key in (("unknown_parameter", "probe_rule"), ("resource_cycle_s", "resource_cycle_s"),
                      ("max_wait_s", "max_wait_s"), ("plc_constants", "FeedRate")):
        yield (name,), key, change_op(parameters=_drop(p.operations[idx].parameters, key))
    yield ("bom_components",), "component_requirements", replace(g, processes={pid: replace(p, parameters={})})
    order = g.orders["ORDER-A"]
    for domain, field, blank in (("soft_deadline", "tardiness_weight", 1), ("hard_deadline", "due_s", None)):
        yield (domain,), field, replace(g, orders={order.order_id: replace(order, **{field: blank})})
    for domain in ("sequence_setup", "run_length_bounds", "sliding_window_caps"):
        yield (domain,), domain, replace(g, flow_rules=_drop(g.flow_rules, domain))
    for domain, key in (("finite_buffer", "capacity"), ("buffer_intake_window", "intake_limit"),
                        ("buffer_soak_rack", "kind"), ("buffer_resequence_policy", "resequence_policy")):
        yield (domain,), key, replace(g, buffers=(_drop(g.buffers[0], key),))
    yield ("execution_locks",), "executions", replace(g, executions={})
    yield ("assembly_kitting",), "assemblies", replace(g, assemblies=())
    yield ("assembly_rebinding",), "binding_policy", replace(g, assemblies=[
        dict(r, slots=[_drop(slot, "binding_policy") for slot in r["slots"]]) for r in g.assemblies])
    yield ("component_shortage",), "kitting_ready", replace(g, assemblies=(_drop(g.assemblies[0], "kitting_ready"),))
    for domain, field in (("unit_routing", "route"), ("unit_hold_scrapped", "status"),
                          ("unmapped_unit_position", "current_position"), ("subassembly_routing", "parent_unit_id")):
        yield (domain,), field, replace(g, units=[_drop(u, field) for u in g.units])
    for domain, field in (("material_consume_at_end", "consume_at"), ("order_scoped_material", "order_id"),
                          ("multi_warehouse_overlap", "allowed_warehouse_ids"), ("intermediate_material_issue", "operation_id")):
        yield (domain,), field, replace(g, material_requirements=[_drop(r, field) for r in g.material_requirements])
    for domain, field in (("time_phased_material", "available_s"), ("earmarked_supply", "operation_id")):
        yield (domain,), field, replace(g, material_supplies=[_drop(r, field) for r in g.material_supplies])
