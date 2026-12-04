"""Cross-record invariants for the read-only topology contract."""

from collections import Counter
from dataclasses import fields
from itertools import pairwise

from .topology import BoundAllocation, BoundExecution
from .slot_reservations import validate_reservations


def _identifier(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid topology identifier {value!r}")
    return value


def _index(rows, key):
    result = {}
    for row in rows:
        for field in fields(row):
            if field.type is str and field.name != "initial_setup":
                _identifier(getattr(row, field.name))
        identity = getattr(row, key)
        if identity in result:
            raise ValueError(f"Duplicate {key}: {identity}")
        result[identity] = row
    return result


def _visits(graph):
    visits = {}
    catalog = {op.operation_instance_id: op.operation_id for p in graph.processes.values() for op in p.operations}
    for unit in graph.units:
        instances = unit.get("operation_instances", ())
        if len(instances) != len(unit["route"]):
            raise ValueError(f"Missing explicit visits on {unit['unit_id']}")
        seen = set()
        for ref, row in zip(unit["route"], instances):
            vid = _identifier(row["operation_instance_id"])
            op = row["operation_id"]
            _identifier(row["route_version"])
            if (vid in visits or op not in catalog.values() or catalog.get(ref, ref) != op
                    or row["unit_id"] != unit["unit_id"] or type(row["visit_index"]) is not int
                    or row["visit_index"] < 1 or (op, row["visit_index"]) in seen
                    or row["route_version"] != unit.get("route_version", row["route_version"])):
                raise ValueError(f"Invalid visit identity {vid}")
            seen.add((op, row["visit_index"]))
            visits[vid] = (unit["order_id"], row)
    return visits


def _ownership(rows, members, visits):
    owners = {}
    for key, record in rows.items():
        if not getattr(record, members):
            raise ValueError(f"Empty {members} on {key}")
        for visit in getattr(record, members):
            if _identifier(visit) not in visits or visit in owners:
                raise ValueError(f"Unknown or repeated visit {visit} in {members}")
            owners[visit] = key
    return owners


def _handoffs(graph, owners):
    rows = graph.topology.handoffs
    _index(rows, "handoff_id")
    _index(rows, "lot_id")
    buffers = {row["buffer_id"] for row in graph.buffers}
    links = set()
    for edge in rows:
        src, dst = edge.source_instance_id, edge.target_instance_id
        if (not owners.get(src) or not owners.get(dst) or owners[src] == owners[dst]
                or edge.buffer_id not in buffers or (src, dst) in links):
            raise ValueError(f"Invalid segment link {edge.handoff_id}")
        amounts = (edge.quantity, edge.output_quantity, edge.input_quantity)
        if any(type(n) is not int or n < 1 for n in amounts) or len(set(amounts)) != 1:
            raise ValueError(f"Non-conserving handoff {edge.handoff_id}")
        if (any(type(n) is not int for n in (edge.transfer_s, edge.available_s))
                or not 0 <= edge.transfer_s <= edge.available_s):
            raise ValueError(f"Invalid handoff clock {edge.handoff_id}")
        links.add((src, dst))
    if owners:
        for unit in graph.units:
            for a, b in pairwise(row["operation_instance_id"] for row in unit["operation_instances"]):
                if owners[a] != owners[b] and (a, b) not in links:
                    raise ValueError(f"Missing cross-segment handoff {a} -> {b}")


def _bindings(graph, slots, batches, members, owners, visits):
    for unit in graph.units:
        position = unit.get("current_position") or {}
        if "slot_id" in position:
            slot = slots.get(position["slot_id"])
            if not slot or position["kind"] != "station" or position["ref_id"] != slot.resource_id:
                raise ValueError(f"Invalid station slot on {unit['unit_id']}")
    for row in (*graph.schedules.values(), *graph.executions.values()):
        if not isinstance(row, (BoundAllocation, BoundExecution)):
            raise ValueError(f"Missing segment identity on {row.operation_instance_id}")
        vid = row.operation_instance_id
        order, visit = visits.get(vid, (None, {}))
        if order != row.order_id or any(getattr(row, key) != visit[key] for key in (
                "unit_id", "operation_id", "visit_index", "route_version")):
            raise ValueError(f"Unbound visit {vid}")
        resources = row.resource_ids if isinstance(row, BoundAllocation) else (row.resource_id,)
        if row.slot_id and (row.slot_id not in slots or slots[row.slot_id].resource_id not in resources):
            raise ValueError(f"Invalid slot binding on {vid}")
        if row.batch_id and (members.get(vid) != row.batch_id or batches[row.batch_id].resource_id not in resources):
            raise ValueError(f"Invalid batch binding on {vid}")
        if owners.get(vid) != row.segment_id:
            raise ValueError(f"Invalid segment binding on {vid}")
    for event in graph.buffer_events:
        vid = event.get("operation_instance_id")
        order, visit = visits.get(vid, (None, {}))
        if (not order or order != event.get("order_id") or event.get("segment_id") != owners[vid]
                or any(event.get(k) != v for k, v in visit.items())
                or event.get("buffer_id") not in {b["buffer_id"] for b in graph.buffers}
                or "slot_id" in event or "batch_id" in event):
            raise ValueError(f"Invalid buffer event binding on {vid}")


def validate_topology(graph):
    t = graph.topology
    if t is None:
        return
    slots = _index(t.slots, "slot_id")
    batches = _index(t.batches, "batch_id")
    segments = _index(t.segments, "segment_id")
    for row in (*t.slots, *t.batches):
        if row.resource_id not in graph.resources:
            raise ValueError(f"Unknown parent resource {row.resource_id}")
    for rid, count in Counter(s.resource_id for s in t.slots).items():
        if count != graph.resources[rid].capacity:
            raise ValueError(f"Slot count differs from capacity on {rid}")
    if any(not isinstance(s.initial_setup, str) for s in t.slots):
        raise ValueError("Invalid slot setup")
    models = {s.planning_model for s in t.segments}
    expected = {"flow_sequence", "discrete_job_shop"} if graph.planning_model == "hybrid_plant" else {graph.planning_model}
    if models != expected:
        raise ValueError("Invalid segment planning models")
    visits = _visits(graph)
    owners = _ownership(segments, "operation_instance_ids", visits)
    if segments and visits.keys() != owners.keys():
        raise ValueError("Every visit must belong to one segment")
    members = _ownership(batches, "member_instance_ids", visits)
    _handoffs(graph, owners)
    _bindings(graph, slots, batches, members, owners, visits)
    validate_reservations(graph, slots)
