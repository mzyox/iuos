"""Admission for a metered batch stage coupled to named downstream slots by one FIFO."""
from collections import Counter, defaultdict
from datetime import datetime

from .batch_contract import _chain_issues, _cycle_valid, batch_coverage
from .strategy_coverage import COVERAGE_HYBRID
from .topology import TimedBatchGraph
from .topology_validation import validate_topology


def hybrid_active(graph):
    return (isinstance(graph, TimedBatchGraph) and graph.planning_model == "hybrid_plant"
            and graph.constraint_coverage_version == COVERAGE_HYBRID)


def hybrid_coverage(graph):
    names = set(batch_coverage(graph))
    names.update(("hybrid_plant", "material_handoff", "resource_slots", "multi_capacity_resource"))
    names.update(("finite_buffer", "buffer_fifo_order"))
    if any(row["min_lag_s"] for row in graph.buffers):
        names.add("min_lag")
    if any(s.unavailable_windows for s in graph.topology.slots):
        names.add("unavailable_windows")
    return tuple(sorted(names))


def _zone_issues(graph, missing):
    zone, = graph.buffers
    if (zone["kind"] != "fifo_lane" or zone.get("initial_occupancy") or zone.get("occupants")
            or zone.get("opening_occupants") or zone["resequence_policy"]["allow_resequence"]
            or len(zone["lanes"]) != 1 or zone["lanes"][0]["units"]
            or zone["lanes"][0]["capacity"] != zone["capacity"] or zone["capacity"] <= 0
            or zone.keys() & {"intake_limit", "intake_window_s", "max_wait_s"}):
        missing["material_handoff"].add(zone["buffer_id"])
    cut = (datetime.fromisoformat(graph.batch_as_of) - datetime.fromisoformat(graph.planning.shift_started_at)).total_seconds()
    materials = {h.material_id for h in graph.topology.handoffs}
    pairs = set()
    for h in graph.topology.handoffs:
        if (h.quantity != 1 or h.stock_uom != "ea" or h.available_s < cut or len(materials) != 1
                or h.available_s > graph.planning.horizon_s):
            missing["material_handoff"].add(h.handoff_id)
        pairs.add((h.source_instance_id, h.target_instance_id))
    return pairs


def _unit_issues(graph, unit, batches, owners, parents, missing, used):
    _chain_issues(graph, unit, batches, missing)
    route = [row["operation_instance_id"] for row in unit["operation_instances"]]
    if (len(route) < 2 or unit.get("current_position") or unit["status"] != "normal" or unit["unit_kind"] != "primary"
            or owners.get(route[0]) != "discrete_job_shop" or route[0] not in batches
            or any(owners.get(vid) != "flow_sequence" or vid in batches for vid in route[1:])):
        missing["unit_routing"].add(unit["unit_id"])
        return
    process = graph.processes[graph.orders[unit["order_id"]].process_key]
    for i, op in enumerate(process.operations[1:], 1):
        resources = {r.resource_id for r in graph.resources.values() if r.dimension == "equipment"
                     and len(op.required_roles) == 1 and r.matches_role(op.required_roles[0])
                     and r.capabilities.issuperset(op.required_capabilities)}
        if len(resources) != 1 or not resources <= parents:
            missing["resource_slots"].add(op.operation_instance_id)
        used["parents"].update(resources)
        if i == 1:
            used["destinations"].update(resources)
        if i == 1 and not resources <= set(graph.buffers[0]["downstream_ids"]):
            missing["material_handoff"].add(route[1])
        if op.parameters.keys() - {"max_wait_s"}:
            missing["unknown_parameter"].add(op.operation_instance_id)
    if process.parameters:
        missing["unknown_parameter"].add(process.process_id)
    return tuple(route[:2])


def hybrid_issues(graph):
    validate_topology(graph)
    t = graph.topology
    if (not hybrid_active(graph) or not t or not t.batches or not t.slots or len(t.segments) != 2
            or len(graph.buffers) != 1 or graph.planning.wall_clock_bound or graph.schedules or graph.executions
            or graph.shared_executions or graph.assemblies or graph.inventory_reservations or graph.assembly_bindings
            or graph.material_requirements or graph.material_supplies or graph.constraints or graph.buffer_events
            or graph.plant_warehouse_lock or graph.materials_warehouse_lock):
        return {"hybrid_plant": (graph.plant_namespace,)}
    missing = defaultdict(set)
    for rule, value in graph.flow_rules.items():
        if value:
            missing[rule].add(graph.plant_namespace)
    if (Counter(u["order_id"] for u in graph.units) != {key: 1 for key in graph.orders}
            or any(o.quantity != 1 for o in graph.orders.values())):
        return {"unit_routing": (graph.plant_namespace,)}
    visits = {v["operation_instance_id"]: (u, v) for u in graph.units for v in u["operation_instances"]}
    batches = {key: b for b in t.batches for key in b.member_instance_ids}
    owners = {key: s.planning_model for s in t.segments for key in s.operation_instance_ids}
    parents = {s.resource_id for s in t.slots}
    for b in t.batches:
        if (not _cycle_valid(b, visits, graph) or b.resource_id in parents
                or b.resource_id not in graph.buffers[0]["upstream_ids"]
                or b.cycle["handling_resource_id"] in parents or graph.resources[b.resource_id].capacity != 1
                or graph.resources[b.cycle["handling_resource_id"]].capacity != 1):
            missing["production_batch"].add(b.batch_id)
    actual = _zone_issues(graph, missing)
    used = defaultdict(set)
    expected = {_unit_issues(graph, u, batches, owners, parents, missing, used) for u in graph.units}
    handlers = {b.cycle["handling_resource_id"] for b in t.batches if hasattr(b, "cycle")}
    sources = {b.resource_id for b in t.batches}
    zone = graph.buffers[0]
    if (len(handlers) != 1 or sources & handlers or used["parents"] != parents
            or sources != set(zone["upstream_ids"]) or used["destinations"] != set(zone["downstream_ids"])):
        missing["hybrid_segment"].update(segment.segment_id for segment in t.segments)
    if actual != expected or len(actual) != len(t.handoffs):
        missing["material_handoff"].update([h.handoff_id for h in t.handoffs] or [graph.plant_namespace])
    return {k: tuple(sorted(v)) for k, v in missing.items()}
