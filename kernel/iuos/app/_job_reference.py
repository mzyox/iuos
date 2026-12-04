"""Project verified order visits and fixed batch phases onto the frozen shift clock."""

from collections import defaultdict
from datetime import datetime, timedelta
import json

from iuos.domain import canonical_json
from iuos.domain.instances import default_instance_id
from iuos.domain.strategy_coverage import COVERAGE_BATCH, COVERAGE_DISCRETE

from ._reference_lanes import _Inventory


def _second(wire, stamp):
    origin, instant = (datetime.fromisoformat(s) for s in (wire["plant"]["shift_start"], stamp))
    if any(t.utcoffset() is None or t.microsecond for t in (origin, instant)):
        raise ValueError("Discrete replay requires exact zoned timestamps")
    return (instant - origin) // timedelta(seconds=1)


def _visit(op):
    return dict(order_id=op.order_id, operation_id=op.operation_id, unit_id=op.unit_id,
                operation_instance_id=op.operation_instance_id, visit_index=op.visit_index,
                route_version=op.route_version, resource_ids=list(op.resource_ids),
                start_s=op.start_s, end_s=op.end_s, release_s=op.end_s, locked=False)


def _batch(wire, plan):
    phases = json.loads(canonical_json(plan.flow_result["batches"]))
    releases = {b["batch_id"]: b["release_s"] for b in phases}
    states = {b["batch_id"]: b["cycle"]["state"] for b in wire["topology"]["batches"]}
    rows = []
    for op in plan.operations:
        row = dict(_visit(op), quantity=op.quantity, segment_id=op.segment_id, batch_id=op.batch_id)
        if op.batch_id:
            row.update(locked=states[op.batch_id] != "formed", release_s=releases[op.batch_id])
        rows.append(row)
    return dict(operations=rows, batches=phases, buffer_events=[])


def _index(records):
    result = {}
    for row in records:
        key = row["order_id"], row["operation_id"]
        if key in result:
            raise ValueError(f"Ambiguous discrete visit {key}")
        result[key] = row
    return result


def _clock(wire, row, side):
    stamp = row.get(side + "s_at")
    value = _second(wire, stamp) if stamp else row.get(side + "_s")
    if type(value) is not int or row.get(side + "_s", value) != value:
        raise ValueError("Inconsistent schedule clocks")
    return value


def _outside(wire, selected, facts):
    bookings = _index(r for r in wire.get("schedules", ()) if r["order_id"] not in selected)
    keys = dict.fromkeys((*bookings, *(k for k in facts if k[0] not in selected)))
    for key in keys:
        aps, fact = bookings.get(key, {}), facts.get(key)
        source = fact or aps
        resources = aps.get("resource_ids", ())
        if fact:
            start = _second(wire, fact["actual_starts_at"])
            if fact["state"] == "completed":
                end = _second(wire, fact["actual_ends_at"])
            else:
                clock = fact if fact.get("starts_at") and fact.get("ends_at") else aps
                end = start + _clock(wire, clock, "end") - _clock(wire, clock, "start")
                if end <= _second(wire, wire["as_of"]):
                    raise ValueError("Expired unselected running occupancy")
            if fact["resource_id"] not in resources:
                resources = fact.get("resource_ids") or [fact["resource_id"]]
        else:
            start, end = (_clock(wire, aps, k) for k in ("start", "end"))
        yield dict(order_id=key[0], operation_id=key[1], operation_instance_id=source.get("operation_instance_id", key[1]),
                   unit_id=source.get("unit_id", ""), resource_ids=list(resources), visit_index=source.get("visit_index", 1),
                   route_version=source.get("route_version", ""), start_s=start, end_s=end, release_s=end, locked=bool(fact))


def _groups(wire, aggregate):
    members = defaultdict(list)
    for unit in wire["units"]:
        if (unit.get("unit_kind", "primary") != "primary" or unit["status"] != "normal"
                or len(set(unit["route"])) != len(unit["route"])):
            raise ValueError("Discrete projection requires unambiguous normal primary routes")
        members[unit["order_id"]].append(unit)
    for order in wire["orders"]:
        units = members[order["order_id"]]
        if not units or len(units) != order["quantity"] or not aggregate and len(units) != 1:
            raise ValueError("Ambiguous discrete order membership")
        units.sort(key=lambda u: u["unit_id"])
    return members


def _rows(wire, plan, members, aggregate, facts):
    rows = [_visit(op) for op in plan.operations]
    scope = set(plan.order_ids) or {row["order_id"] for row in rows}
    rows.extend(_outside(wire, scope, facts))
    indexed = _index(rows)
    if facts.keys() - indexed.keys():
        raise ValueError("Missing discrete history")
    for key, row in indexed.items():
        row["locked"] = key in facts
        if aggregate:
            continue
        unit, = members[key[0]]
        uid = unit["unit_id"]
        if row["unit_id"] and row["unit_id"] != uid:
            raise ValueError("Discrete operation belongs to another unit")
        if not row["unit_id"] and row["operation_instance_id"] == key[1]:
            row["operation_instance_id"] = default_instance_id(key[1], uid, row["visit_index"])
        row["unit_id"] = uid
    return rows


def _energy(resource, duration):
    metrics = resource.get("metrics", {})
    return round(100 * max(0, metrics.get("power_kw", 0) * duration / 3600 + metrics.get("cycle_cost", 0)))


def _costs(wire, rows, members):
    resources = {r["resource_id"]: r for r in wire["resources"]}
    tables = {op: table for op, table in wire["processes"].get("sequence_setup", {}).items()
              if any(c.get("duration_s") or c.get("cost") for targets in table.values() for c in targets.values())}
    previous = {rid: r.get("initial_setup") for rid, r in resources.items()}
    for row in sorted(rows, key=lambda r: r["start_s"]):
        elapsed = row["end_s"] - row["start_s"]
        row["energy_cost"] = 0 if row["locked"] else sum(_energy(resources[r], elapsed) for r in row["resource_ids"])
        stage = row["operation_id"]
        if stage in tables:
            rid, = row["resource_ids"]
            family, = {u["attributes"][stage] for u in members[row["order_id"]]}
            cell = tables[stage][previous[rid]][family]
            row.update(setup_from=previous[rid], setup_to=family, setup_s=cell["duration_s"], setup_cost=cell["cost"])
            previous[rid] = family
            if not row["locked"] and row["setup_s"]:
                row["setup_start_s"] = row["start_s"] - row["setup_s"]


def _moves(wire, zone, rows, members, facts):
    sources, sinks = defaultdict(list), defaultdict(list)
    for index, row in enumerate(rows):
        group = set(row["resource_ids"])
        for field, endpoint in (("upstream_ids", sources), ("downstream_ids", sinks)):
            if group.intersection(zone[field]):
                endpoint[row["order_id"]].append((index, row))
    opening = set(zone["occupants"])
    for oid in sinks.keys() | sources.keys():
        (dest_index, after), = sinks[oid]
        pieces = [u["unit_id"] for u in members[oid]]
        if not zone.get("intake_limit"):
            pieces = pieces[:1]
        if after["locked"]:
            continue
        if opening.intersection(pieces):
            if not opening.issuperset(pieces):
                raise ValueError("Split opening transfer")
            opening.difference_update(pieces)
        else:
            (src_index, before), = sources[oid]
            fact = facts.get((oid, before["operation_id"]), {})
            if fact.get("state") == "completed":
                if before["end_s"] == after["start_s"] == _second(wire, wire["as_of"]):
                    continue
                raise ValueError("Completed transfer lacks a physical opening location")
            yield before["end_s"], True, (before["start_s"], src_index), pieces, before
        yield after["start_s"], False, dest_index, pieces, after
    if opening:
        raise ValueError("Missing opening inventory withdrawal")


def _ledger(zone, moves):
    stock = _Inventory(zone)
    grouped = defaultdict(lambda: ([], []))
    for at, inbound, rank, pieces, row in moves:
        grouped[at][int(inbound)].append((rank, pieces, row))
    capacity = min(zone["capacity"], sum(stock.capacity.values()))
    for at, (outgoing, incoming) in sorted(grouped.items()):
        incoming.sort()
        outgoing.sort()
        # Admit whole lots in processing order, pull ready lots, retry blocked lots at the same second.
        while incoming or outgoing:
            waiting, blocked = [], []
            for item in incoming:
                _, pieces, row = item
                if stock.count + len(pieces) <= capacity:
                    for uid in pieces:
                        yield stock.admit(uid, row, at)
                else:
                    blocked.append(item)
            for item in outgoing:
                _, pieces, row = item
                if all(any(uid in lane for lane in stock.lanes.values()) for uid in pieces):
                    for uid in pieces:
                        yield stock.withdraw(uid, row, at)
                else:
                    waiting.append(item)
            if len(waiting) == len(outgoing) and len(blocked) == len(incoming):
                raise ValueError("No physical transfer ordering at the planned second")
            outgoing, incoming = waiting, blocked


def job_reference(wire, plan):
    """Build visit, cost and movement evidence only from a verified plan and its wire snapshot."""
    if wire["plant"]["planning_model"] != "discrete_job_shop" or not plan.feasible:
        raise ValueError("Expected a feasible discrete plan")
    if plan.constraint_coverage_version == COVERAGE_BATCH:
        return _batch(wire, plan)
    aggregate = plan.constraint_coverage_version == COVERAGE_DISCRETE
    members = _groups(wire, aggregate)
    facts = _index(r for r in wire.get("executions", ()) if r["state"] in ("running", "completed"))
    rows = _rows(wire, plan, members, aggregate, facts)
    moves = []
    for zone in wire.get("buffers", ()):
        moves.extend(_ledger(zone, _moves(wire, zone, rows, members, facts)))
    result = dict(operations=rows, buffer_events=sorted(moves, key=lambda e: e["at_s"]))
    if aggregate:
        _costs(wire, rows, members)
        result.update(total_cost=plan.total_cost)
    return result


def job_claims(wire, plan):
    """Bind legacy singleton issues to their physical visit. Aggregate extension IDs remain order level."""
    claims = json.loads(canonical_json(plan.material_lot_allocations))
    if not claims or plan.constraint_coverage_version in (COVERAGE_BATCH, COVERAGE_DISCRETE):
        return claims
    members = _groups(wire, False)
    for claim in claims:
        unit, = members[claim["order_id"]]
        if claim.get("unit_id") != unit["unit_id"]:
            raise ValueError("Discrete claim does not identify the scheduled unit")
        if claim.get("operation_instance_id") == claim["operation_id"]:
            claim["operation_instance_id"] = default_instance_id(claim["operation_id"], unit["unit_id"])
    return claims
