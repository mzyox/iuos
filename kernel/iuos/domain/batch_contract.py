"""Admit one frozen, explicitly metered batch segment for analysis only."""
from collections import Counter, defaultdict
from .canonical import sha256_hex
from .strategy_coverage import COVERAGE_BATCH
from .topology import TimedBatch, TimedBatchGraph
from .topology_validation import validate_topology


def batch_active(graph):
    return isinstance(graph, TimedBatchGraph) and graph.constraint_coverage_version == COVERAGE_BATCH


def batch_coverage(graph):
    names = {"production_batch", "hybrid_segment", "resource_assignment", "resource_non_overlap", "hard_deadline"}
    if any(r.shift_quota is not None for r in graph.resources.values()):
        names.add("shift_quota")
    if any(r.unavailable_windows for r in graph.resources.values()):
        names.add("unavailable_windows")
    for p in graph.processes.values():
        for op in p.operations:
            if op.predecessor_ids:
                names.add("precedence")
            if op.min_lag_s:
                names.add("min_lag")
            if "max_wait_s" in op.parameters:
                names.add("max_wait_s")
    return tuple(sorted(names))


def _cycle_valid(b, visits, graph):
    if not isinstance(b, TimedBatch) or b.stock_uom != "ea":
        return False
    c = b.cycle
    handler = graph.resources.get(c["handling_resource_id"])
    if (not handler or handler.resource_id == b.resource_id or handler.shift_quota is not None
            or graph.resources[b.resource_id].dimension != "equipment"):
        return False
    if c["membership_sha256"] != sha256_hex([b.batch_id, b.resource_id, b.stock_uom, b.recipe_family,
                                             sorted(b.member_instance_ids)]):
        return False
    if not c["min_load"] <= len(b.member_instance_ids) <= c["max_load"]:
        return False
    if any(type(c[k]) is not int or not 0 < c[k] < 2**60 for k in
           ("min_load", "max_load", "load_s", "process_s", "unload_s")):
        return False
    for name in ("load_windows_s", "unload_windows_s"):
        if not c[name] or any(len(row) != 2 or any(type(x) is not int for x in row) or row[0] >= row[1] for row in c[name]):
            return False
    ids = set()
    for key in b.member_instance_ids:
        unit, visit = visits[key]
        ids.add(visit["operation_id"])
        if unit["attributes"].get(visit["operation_id"]) != b.recipe_family:
            return False
    clocks = ("load_start_s", "load_end_s", "start_s", "end_s", "unload_start_s", "release_s")
    n = len(c["actual"])
    sizes = dict(formed=(0,), loading=(1,), running=(3, 4), unloading=(5,), completed=(6,))
    return (len(ids) == 1 and n in sizes.get(c["state"], ()) and set(c["actual"]) == set(clocks[:n])
            and all(type(v) is int for v in c["actual"].values()))


def _chain_issues(graph, unit, batches, missing):
    order = graph.orders.get(unit["order_id"])
    process = graph.processes.get(order.process_key) if order else None
    route = unit["operation_instances"]
    if not process or len(route) != len(process.operations):
        missing["unit_routing"].add(unit["unit_id"])
        return
    previous = None
    for index, (visit, op) in enumerate(zip(route, process.operations)):
        key = visit["operation_instance_id"]
        if any(visit[field] != getattr(op, field) for field in (
                "operation_instance_id", "unit_id", "operation_id", "visit_index", "route_version")):
            missing["ambiguous_operation_instance"].add(key)
        if op.predecessor_ids != ((previous,) if index else ()):
            missing["operation_dag"].add(key)
        if len(op.required_roles) != 1:
            missing["resource_assignment"].add(key)
            continue
        valid = {r.resource_id for r in graph.resources.values() if r.dimension == "equipment"
                 and r.matches_role(op.required_roles[0]) and r.capabilities.issuperset(op.required_capabilities)}
        if index == 0:
            batch = batches.get(key)
            if (not isinstance(batch, TimedBatch) or batch.resource_id not in valid
                    or op.processing_s != batch.cycle["process_s"] or op.parameters or op.min_lag_s):
                missing["production_batch"].add(key)
        elif len(valid) != 1 or op.processing_s <= 0:
            missing["resource_assignment"].add(key)
        wait = op.parameters.get("max_wait_s", 0)
        if type(wait) is not int or wait < 0:
            missing["max_wait_s"].add(key)
        previous = key


def batch_issues(graph):
    validate_topology(graph)
    missing = defaultdict(set)
    t = graph.topology
    if (not t or not t.batches or len(t.segments) != 1 or t.slots or t.handoffs
            or graph.planning_model != "discrete_job_shop" or graph.planning.wall_clock_bound
            or graph.schedules or graph.executions or graph.shared_executions or graph.buffer_events
            or graph.assemblies or graph.buffers or graph.inventory_reservations or graph.assembly_bindings
            or graph.material_requirements or graph.material_supplies or graph.constraints):
        return {"production_batch": (graph.plant_namespace,)}
    if any(r.capacity != 1 for r in graph.resources.values()):
        missing["multi_capacity_resource"].update(r.resource_id for r in graph.resources.values() if r.capacity != 1)
    counts = Counter(u["order_id"] for u in graph.units)
    if counts != {k: 1 for k in graph.orders} or any(o.quantity != 1 for o in graph.orders.values()):
        missing["unit_routing"].add(graph.plant_namespace)
    visits = {v["operation_instance_id"]: (u, v) for u in graph.units for v in u["operation_instances"]}
    members = {k: b for b in t.batches for k in b.member_instance_ids}
    for rule, value in graph.flow_rules.items():
        if value:
            missing[rule].add(graph.plant_namespace)
    for b in t.batches:
        if not _cycle_valid(b, visits, graph):
            missing["production_batch"].add(b.batch_id)
    for u in graph.units:
        _chain_issues(graph, u, members, missing)
        route = u["operation_instances"]
        if (not route or route[0]["operation_instance_id"] not in members or u["status"] != "normal"
                or u["unit_kind"] != "primary" or u.get("current_position")
                or any(v["operation_instance_id"] in members for v in route[1:])):
            missing["unit_routing"].add(u["unit_id"])
    for p in graph.processes.values():
        if p.parameters:
            missing["unknown_parameter"].add(p.process_id)
        for op in p.operations:
            if op.parameters.keys() - {"max_wait_s"}:
                missing["unknown_parameter"].add(op.operation_id)
    return {k: tuple(sorted(v)) for k, v in missing.items()}
