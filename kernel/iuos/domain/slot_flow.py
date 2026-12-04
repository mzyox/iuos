"""Admission and projection for single-segment flow with explicit physical slots."""

from datetime import datetime

from .strategy_coverage import COVERAGE_SLOTS
from .topology import TopologyGraph
from .topology_validation import validate_topology


def _precise_progress(graph, parents):
    running, locked = {}, {}
    shift = datetime.fromisoformat(graph.planning.shift_started_at)
    for row in graph.executions.values():
        if (row.resource_id in parents) != bool(row.slot_id):
            return False
        if row.state == "completed" and (not row.actual_ends_at or datetime.fromisoformat(row.actual_ends_at) <= shift):
            return False
        if row.assignment_locked():
            if row.operation_instance_id in locked:
                return False
            locked[row.operation_instance_id] = row.resource_id, row.slot_id
        if row.state == "running":
            if row.unit_id in running:
                return False
            running[row.unit_id] = row.resource_id, row.slot_id
    for row in graph.schedules.values():
        if len(row.resource_ids) != 1 or (row.resource_ids[0] in parents) != bool(row.slot_id):
            return False
        if row.operation_instance_id in locked and locked[row.operation_instance_id] != (row.resource_ids[0], row.slot_id):
            return False
    for unit in graph.units:
        pos = unit.get("current_position")
        if not pos:
            continue
        uid = unit["unit_id"]
        if pos["kind"] != "station":
            if uid in running:
                return False
            continue
        observed = pos["ref_id"], pos.get("slot_id", "")
        if observed[0] in parents and not observed[1]:
            return False
        if (uid in running or unit["status"] == "normal") and running.get(uid) != observed:
            return False
    return True


def _exact_marriages(graph):
    units = {u["unit_id"]: u for u in graph.units}
    seen = set()
    for kit in graph.assemblies:
        parent, target = kit["parent_unit_id"], kit["operation_id"]
        visits = [v["operation_instance_id"] for v in units.get(parent, {}).get("operation_instances", ())
                  if target in (v["operation_id"], v["operation_instance_id"])]
        if len(visits) != 1 or visits[0] in seen:
            return False
        seen.add(visits[0])
    return True


def explicit_flow(graph):
    if not isinstance(graph, TopologyGraph) or graph.constraint_coverage_version != COVERAGE_SLOTS:
        return False
    t, flow = graph.topology, graph.planning.flow
    if (not t or not flow or not t.slots or len(t.segments) != 1 or t.handoffs or t.batches
            or graph.planning_model != "flow_sequence" or t.segments[0].planning_model != "flow_sequence"
            or graph.inventory_reservations or graph.assembly_bindings or graph.buffer_events or not _exact_marriages(graph)
            or graph.shared_executions):
        return False
    validate_topology(graph)
    if not _precise_progress(graph, {s.resource_id for s in t.slots}):
        return False
    for slot in t.slots:
        line = flow.lines.get(slot.resource_id)
        if not line or not slot.initial_setup or slot.initial_setup not in flow.sequence_setup[line.stage]:
            return False
    return all(sum(s.resource_id == rid for s in t.slots) == line.capacity
               for rid, line in flow.lines.items() if line.capacity > 1)


def slot_model(graph):
    if not explicit_flow(graph):
        return {}
    slots = {}
    for row in graph.topology.slots:
        slots.setdefault(row.resource_id, {})[row.slot_id] = row.initial_setup
    windows = {row.slot_id: row.unavailable_windows + tuple(
        (r["starts_at"], r["ends_at"]) for r in getattr(row, "reservations", ()) if r["effect"] == "capacity_only"
    ) for row in graph.topology.slots}
    positions = {u["unit_id"]: pos["slot_id"] for u in graph.units
                 if (pos := u.get("current_position")) and pos.get("slot_id")}
    positions.update({r.unit_id: r.slot_id for r in graph.executions.values() if r.state == "running" and r.slot_id})
    return dict(resource_slots=slots, segment_id=graph.topology.segments[0].segment_id,
                slot_windows=windows, station_slots=positions)
