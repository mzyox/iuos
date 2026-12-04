"""Small protocol cuts used to exercise each K0 scheduling domain."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta

from southbound_kit.mock_receiver.topology import validate_topology
from southbound_kit.mock_receiver.validation import validate
from tests.fakes.automotive_emitter.model import example
from tests.fakes.k0_snapshots import schedulable_view, translate


JOB, FLOW = "discrete_job_shop", "flow_sequence"


def checked_graph(v):
    validate("snapshot", v)
    validate_topology(v)
    return translate(v)


def stamp(view, seconds):
    return (datetime.fromisoformat(view["plant"]["shift_start"]) + timedelta(seconds=seconds)).isoformat()


def cut(model, count=2):
    v = schedulable_view(model)
    v["plant"]["capacity_semantics"] = "concurrent_v2"
    v["buffers"][0].update(min_lag_s=0, capacity=1)
    v["buffers"][0]["lanes"][0]["capacity"] = 1
    order, unit = v["orders"][0], v["units"][0]
    for n in range(1, count):
        oid = order["order_id"] if model == FLOW else f"matrix-order-{n}"
        v["units"].append(dict(deepcopy(unit), order_id=oid, unit_id=f"matrix-unit-{n}"))
        if model == JOB:
            v["orders"].append(dict(order, order_id=oid))
    if model == FLOW:
        order["quantity"] = count
    return v


def materials(v, stage="finish", *, by_order=False):
    ledger = deepcopy(example("assembly")["materials"])
    demand, supply = ledger["requirements"][0], ledger["supplies"][0]
    demand.pop("order_id")
    demand.update(operation_id=stage, consume_at="start")
    if by_order:
        demand["order_id"] = v["orders"][0]["order_id"]
    else:
        demand["option_code"] = "coat"
        for u in v["units"]:
            u["options"] = ["coat"]
    supply.update(available_at=stamp(v, 600), available_s=600, available=4, on_hand=4)
    v["materials"] = ledger


def parallel(v):
    first = v["resources"][0]
    other = dict(deepcopy(first), resource_id="parallel-form")
    v["resources"].append(other)
    v["buffers"][0]["upstream_ids"].append(other["resource_id"])
    return other


def assembly(v, *, ready):
    parent = v["units"][0]
    if ready:
        child = dict(deepcopy(parent), unit_id="component", unit_kind="subassembly", parent_unit_id=parent["unit_id"],
                     attributes={"item_id": "module"}, route=[])
        v["units"].append(child)
    slot = dict(slot_id="s1", quantity=1, compatible_types=["module"], bound_unit_ids=["component"] if ready else [])
    v["assemblies"] = [dict(parent_unit_id=parent["unit_id"], operation_id="finish", kitting_ready=ready, slots=[slot])]


def forked_dag(v):
    prep = dict(deepcopy(v["processes"]["operations"][0]), operation_id="prep", duration_s=180,
                required_roles=["prep"])
    standalone = dict(deepcopy(v["resources"][0]), role="prep", resource_id="machine-prep")
    standalone["layout"].update(upstream_ids=[], downstream_ids=[])
    v["resources"].append(standalone)
    v["processes"]["operations"].append(prep)
    v["processes"]["operations"][1]["predecessor_ids"].append("prep")
    for u in v["units"]:
        u["route"].insert(0, "prep")
    return checked_graph(v)


LOT_DOMAINS = ("material_consume_at_end", "multi_warehouse_overlap", "earmarked_supply", "order_scoped_material")


def lot_graph(model, domain):
    v = cut(model, 1)
    materials(v, by_order=True)
    demand, = v["materials"]["requirements"]
    lot, = v["materials"]["supplies"]
    if domain == "material_consume_at_end":
        demand["consume_at"] = "end"
    elif domain == "earmarked_supply":
        lot.update(order_id=demand["order_id"], operation_id=demand["operation_id"])
        v["materials"]["supplies"].append(dict(lot, supply_id="other-earmark", operation_id="form"))
    elif domain == "multi_warehouse_overlap":
        demand["allowed_warehouse_ids"].append("east")
        v["materials"]["requirements"].append(dict(demand, demand_id="overlap", allowed_warehouse_ids=["east", "west"]))
        v["materials"]["supplies"].append(dict(lot, supply_id="west-lot", warehouse_id="west"))
    return checked_graph(v)


def make_graph(model, domain):
    if domain in ("unit_rework_repair", "flow_reentry"):
        from tests.helpers.rework_cases import rework_view
        return checked_graph(rework_view(model))
    if domain == "assembly_rebinding":
        from tests.helpers.substitute_cases import substitute_view
        return checked_graph(substitute_view(model))
    if domain in ("subassembly_routing", "assembly_kitting"):
        from tests.helpers.marriage_cases import marriage_view
        return checked_graph(marriage_view(model, lag=2))
    if domain in LOT_DOMAINS:
        return lot_graph(model, domain)
    if domain == "unit_hold_scrapped":
        from tests.helpers.isolation_cases import isolation_view
        return checked_graph(isolation_view(model))
    if model == JOB and domain == "operation_dag":
        return forked_dag(cut(JOB, 1))
    return _standard_graph(model, domain)


def _standard_graph(model, domain):
    count = 3 if domain in ("multi_capacity_resource", "sliding_window_caps", "run_length_bounds") else 2
    if domain == "bom_components":
        count = 1
    v = cut(model, count)
    r, op = v["resources"][0], v["processes"]["operations"]
    buf, proc = v["buffers"][0], v["processes"]
    if domain in ("resource_assignment", "flow_operation_assignment"):
        other = parallel(v)
        r["capabilities"].append("precision")
        op[0]["required_capabilities"].append("precision")
        other["capabilities"] = ["type"]
    elif domain == "shift_quota":
        parallel(v)
        r["shift_quota"] = 1
    elif domain == "multi_capacity_resource":
        r["capacity"] = 2
    elif domain == "unavailable_windows":
        r["unavailable_windows"] = [[stamp(v, 0), stamp(v, 100)]]
    elif domain in ("min_lag", "flow_operation_lag"):
        op[-1]["min_lag_s"] = 75
    elif domain == "max_wait_s":
        op[-1]["parameters"]["max_wait_s"] = 0
    elif domain == "execution_locks":
        v = cut(model, 1)
        record = dict(execution_id="completed-fact", order_id=v["orders"][0]["order_id"], operation_id="form",
                      resource_id="machine-form", state="completed", completed_quantity=1,
                      actual_starts_at=stamp(v, 0), actual_ends_at=stamp(v, 60),
                      starts_at=stamp(v, 0), ends_at=stamp(v, 60))
        if model == FLOW:
            record["unit_id"] = v["units"][0]["unit_id"]
        v["executions"] = [record]
    elif domain == "soft_deadline":
        for order in v["orders"]:
            order.update(due_s=60, due_at=stamp(v, 60))
    elif domain in ("time_phased_material", "intermediate_material_issue", "bom_components"):
        stage = "form" if domain == "intermediate_material_issue" else "finish"
        materials(v, stage, by_order=model == JOB)
        if domain == "bom_components":
            v["orders"][0]["process_parameters"] = {"component_requirements": [
                dict(operation_id=stage, item="RESIN", quantity=1, output_qty=1)]}
    elif domain == "buffer_intake_window":
        buf.update(intake_window_s=180, intake_limit=1)
    elif domain == "sequence_setup":
        proc["sequence_setup"]["form"]["type"]["type"] = dict(duration_s=10, cost=2)
    elif domain == "run_length_bounds":
        proc["run_length_bounds"] = {"machine-finish": {"minimum": 1, "maximum": 1}}
        v["units"][1]["attributes"]["finish"] = "other"
        proc["sequence_setup"]["finish"] = {a: {b: dict(duration_s=0, cost=0) for b in ("type", "other")}
                                            for a in ("type", "other")}
    elif domain == "sliding_window_caps":
        for unit in v["units"][:2]:
            unit["options"] = ["coat"]
        proc["sliding_window_caps"] = [dict(option="coat", window=2, limit=1)]
    elif domain == "resource_cycle_s":
        op[0]["parameters"]["resource_cycle_s"] = {"machine-form": 37}
    return checked_graph(v)


def rejected_graph(model, domain):
    v = cut(model)
    op, buf = v["processes"]["operations"][-1], v["buffers"][0]
    if domain == "unknown_parameter":
        op["parameters"]["unregistered_wait"] = 17
    elif domain in ("buffer_resequence_policy", "buffer_soak_rack"):
        buf["kind"] = "multi_lane" if domain == "buffer_resequence_policy" else "soak_rack"
    elif domain in ("buffer_intake_window", "multi_capacity_resource", "resource_cycle_s"):
        return make_graph(model, domain)
    elif domain == "unit_rework_repair":
        v["units"][0]["status"] = "rework"
    elif domain == "assembly_rebinding":
        from tests.helpers.marriage_cases import marriage_view
        v = marriage_view(model)
        v["assemblies"][0]["binding_policy"] = "rebindable"
    elif domain == "intermediate_material_issue":
        materials(v, "form", by_order=model == JOB)
    elif domain == "sequence_setup":
        v["processes"]["sequence_setup"] = {"form": {"type": {"type": dict(duration_s=30, cost=2)}}}
    elif domain == "sliding_window_caps":
        v["processes"]["sliding_window_caps"] = [dict(option="coat", window=1, limit=0)]
    elif domain == "run_length_bounds":
        v["processes"]["run_length_bounds"] = {"machine-form": dict(minimum=2, maximum=2)}
    elif domain == "unmapped_unit_position":
        v["units"][0]["current_position"] = dict(kind="station", ref_id="machine-form", lane_id=None, position_index=None)
    elif domain == "flow_reentry":
        v["units"][0]["route"].append("form")
    elif domain == "bom_components":
        v["orders"][0]["process_parameters"] = {"component_requirements": [
            dict(operation_id="finish", item="RESIN", quantity=1, output_qty=1)]}
    elif domain == "ambiguous_operation_instance" and model == FLOW:
        for u in v["units"]:
            u["operation_instances"] = [dict(operation_id=stage, operation_instance_id=stage) for stage in u["route"]]
    elif domain == "ambiguous_operation_instance":
        g = checked_graph(v)
        pid, p = next(iter(g.processes.items()))
        return replace(g, processes={**g.processes, pid: replace(p, operations=(*p.operations, p.operations[0]))})
    elif domain == "unit_routing":
        g = checked_graph(v)
        u = g.units[0]
        return replace(g, units=(*g.units, {**u, "unit_id": "diverted", "route": ["finish"]}))
    elif domain in ("flow_operation_precedence", "operation_dag"):
        return extra_predecessor(v)
    else:
        raise KeyError(domain)
    return checked_graph(v)


def extra_predecessor(v):
    op = dict(deepcopy(v["processes"]["operations"][0]), operation_id="prep", required_roles=["prep"])
    res = dict(deepcopy(v["resources"][0]), role="prep", resource_id="machine-prep")
    res["layout"].update(upstream_ids=[], downstream_ids=["prep-buffer"])
    v["resources"][0]["layout"]["upstream_ids"].append("prep-buffer")
    v["resources"].append(res)
    v["buffers"].append(dict(deepcopy(v["buffers"][0]), buffer_id="prep-buffer",
                             upstream_ids=["machine-prep"], downstream_ids=["machine-form"]))
    v["processes"]["operations"][0]["predecessor_ids"] = ["prep"]
    v["processes"]["operations"][1]["predecessor_ids"] = ["form", "prep"]
    v["processes"]["operations"].append(op)
    v["processes"]["sequence_setup"]["prep"] = deepcopy(v["processes"]["sequence_setup"]["form"])
    for u in v["units"]:
        u["route"].insert(0, "prep")
        u["attributes"]["prep"] = "type"
    return checked_graph(v)
