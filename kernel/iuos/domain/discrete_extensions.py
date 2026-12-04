"""Admission for opt-in, aggregate discrete processing with known units and physical resources."""
from collections import Counter, defaultdict
from datetime import datetime
from math import isfinite
from typing import Mapping

from .assembly import assembly_mode
from .strategy_coverage import COVERAGE_DISCRETE
from .topology import DiscreteGraph


def discrete_wire(view):
    if view.get("protocol_version") != "1.1" or view["plant"]["planning_model"] != "discrete_job_shop":
        return False
    proc = view["processes"]
    return (any("resource_cycle_s" in op["parameters"] for op in proc["operations"])
            or any(row.get("intake_limit") or row.get("intake_window_s") for row in view["buffers"])
            or any(change["duration_s"] or change.get("cost") for table in proc["sequence_setup"].values()
                   for targets in table.values() for change in targets.values()))


def discrete_active(graph):
    return isinstance(graph, DiscreteGraph) and graph.constraint_coverage_version == COVERAGE_DISCRETE


def _eligible(graph, op):
    return {role: [r for r in graph.resources.values() if (role is None or r.matches_role(role))
                   and r.capabilities.issuperset(op.required_capabilities)] for role in (op.required_roles or (None,))}


def _cycles(graph, op, choices):
    mapping = op.parameters["resource_cycle_s"]
    if not isinstance(mapping, Mapping) or not mapping or not all(choices.values()):
        return False
    primary = [role for role, resources in choices.items() if any(r.dimension == "equipment" for r in resources)]
    if len(primary) != 1 or len(choices) != len(op.required_roles):
        return False
    machines = choices[primary[0]]
    return (all(r.dimension == "equipment" for r in machines) and set(mapping) == {r.resource_id for r in machines}
            and all(type(v) is int and 0 < v < 2**62 for v in mapping.values()))


def _setup(graph, op, choices, table, users):
    if len(op.required_roles) != 1 or len(choices[op.required_roles[0]]) != 1:
        return False
    machine, = choices[op.required_roles[0]]
    if (machine.dimension != "equipment" or machine.capacity != 1 or not machine.initial_setup
            or users[machine.resource_id] != {op.operation_id}):
        return False
    groups = defaultdict(set)
    for u in graph.units:
        groups[u["order_id"]].add(u["attributes"].get(op.operation_id))
    if any(len(v) != 1 or not all(v) for v in groups.values()):
        return False
    families = set().union(*groups.values())
    for prior in families | {machine.initial_setup}:
        for current in families:
            change = table.get(prior, {}).get(current, {})
            if any(type(change.get(k)) is not int or change[k] < 0 for k in ("duration_s", "cost")):
                return False
    return True


def _event_issues(graph, zones, missing):
    facts = {(r.order_id, r.operation_id): r for r in graph.executions.values() if r.state == "completed"}
    groups = defaultdict(list)
    owners = {u["unit_id"]: u["order_id"] for u in graph.units}
    for event in graph.buffer_events:
        order, op = event.get("order_id"), event.get("operation_id")
        zone = zones.get(event["buffer_id"])
        fact = facts.get((order, op))
        uid = event.get("unit_id")
        if (not fact or not fact.actual_ends_at or event["kind"] != "buffer_enter" or not zone
                or zone.upstream != op or (uid and owners.get(uid) != order)
                or event.get("operation_instance_id", fact.operation_instance_id) != fact.operation_instance_id
                or datetime.fromisoformat(event["occurred_at"]) != datetime.fromisoformat(fact.actual_ends_at)):
            missing["buffer_intake_window"].add(event["event_id"])
            continue
        groups[event["buffer_id"], order, op].append(event)
    for (bid, order, _), rows in groups.items():
        identities = {r.get("unit_id") for r in rows}
        if (len(identities) != len(rows) or order not in graph.orders
                or sum(r.get("completed_quantity", 0) for r in rows) != graph.orders[order].quantity
                or any(r.get("unit_id") and r.get("completed_quantity") != 1 for r in rows)):
            missing["buffer_intake_window"].add(bid)


def _intake(graph, missing, users):
    zones = {b.buffer_id: b for b in graph.planning.inter_stage_buffers}
    for row in graph.buffers:
        if not (row.get("intake_limit") or row.get("intake_window_s")):
            continue
        bid = row["buffer_id"]
        if (bid not in zones or row.get("occupants") or row.get("initial_occupancy") or row.get("occupancy")
                or any(type(row.get(k)) is not int or row[k] <= 0 for k in ("intake_limit", "intake_window_s"))):
            missing["buffer_intake_window"].add(bid)
            continue
        zone = zones[bid]
        for key, op in (("upstream_ids", zone.upstream), ("downstream_ids", zone.downstream)):
            machines = {rid for rid in users if op in users[rid] and graph.resources[rid].dimension == "equipment"}
            if not machines or set(row[key]) != machines:
                missing["buffer_intake_window"].add(bid)
    _event_issues(graph, zones, missing)


def discrete_issues(graph):
    missing = defaultdict(set)
    counts = Counter(u["order_id"] for u in graph.units)
    if (assembly_mode(graph) or graph.shared_executions or any(u["status"] != "normal" for u in graph.units)
            or counts != {k: o.quantity for k, o in graph.orders.items()}):
        missing["unit_routing"].add(graph.plant_namespace)
    for r in graph.resources.values():
        if any(not isfinite(r.metrics.get(k, 0)) or r.metrics.get(k, 0) < 0 for k in ("cycle_cost", "power_kw")):
            missing["resource_cycle_s"].add(r.resource_id)
    ops = [op for process in graph.processes.values() for op in process.operations]
    users = defaultdict(set)
    for op in ops:
        for group in _eligible(graph, op).values():
            for r in group:
                users[r.resource_id].add(op.operation_id)
    setups = {k: table for k, table in graph.flow_rules["sequence_setup"].items()
              if any(c["duration_s"] or c.get("cost") for targets in table.values() for c in targets.values())}
    for op in ops:
        choices = _eligible(graph, op)
        key = op.operation_id
        if "resource_cycle_s" in op.parameters and not _cycles(graph, op, choices):
            missing["resource_cycle_s"].add(key)
        if key in setups and not _setup(graph, op, choices, setups[key], users):
            missing["sequence_setup"].add(key)
    for key in setups.keys() - {op.operation_id for op in ops}:
        missing["sequence_setup"].add(key)
    for row in graph.executions.values():
        if row.state == "completed" and (row.order_id not in graph.orders or
                                         row.completed_quantity != graph.orders[row.order_id].quantity):
            missing["ambiguous_operation_instance"].add(row.operation_instance_id)
    _intake(graph, missing, users)
    from .discrete_records import record_issues
    for kind, rows in record_issues(graph).items():
        missing[kind].update(rows)
    return {key: tuple(sorted(items)) for key, items in missing.items()}
