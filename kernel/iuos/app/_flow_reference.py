"""Project a verified flow witness onto shift seconds without running the twin."""

from collections import defaultdict, deque
from datetime import datetime, timedelta
from itertools import pairwise

from iuos.domain.instances import default_instance_id
from iuos.domain.rework import routed_units
from ._reference_lanes import _Inventory


_SETUP = ("setup_from", "setup_to", "setup_s", "setup_cost")


def _second(wire, stamp):
    origin, instant = (datetime.fromisoformat(s) for s in (wire["plant"]["shift_start"], stamp))
    if any(x.utcoffset() is None or x.microsecond for x in (origin, instant)):
        raise ValueError("Flow reference requires exact zoned seconds")
    return (instant - origin) // timedelta(seconds=1)


def _key(row):
    iid = row.get("operation_instance_id") or default_instance_id(
        row["operation_id"], row["unit_id"], row.get("visit_index", 1))
    return row["order_id"], iid


def _index(rows):
    result = {}
    for row in rows:
        key = _key(row)
        if key in result:
            raise ValueError(f"Duplicate flow evidence for {key}")
        result[key] = row
    return result


def _outside(wire, selected, facts):
    outside = _index(row for row in wire.get("schedules", ()) if row["order_id"] not in selected)
    for key, aps in outside.items():
        fact = facts.get(key)
        source = fact or aps
        uid = source["unit_id"]
        if not uid or source.get("quantity", 1) != 1:
            raise ValueError("Outside flow allocations require one physical unit")
        clocks = {}
        for side in ("start", "end"):
            stamp = source.get(("actual_" if fact else "") + side + "s_at")
            sec = _second(wire, stamp) if stamp else source.get(side + "_s")
            if type(sec) is not int or fact and not stamp:
                raise ValueError("Outside MES occupancy requires actual start and end")
            clocks[side + "_s"] = sec
        resources = [source["resource_id"]] if fact else list(source["resource_ids"])
        extra = {k: source[k] for k in ("slot_id", "segment_id") if k in source}
        yield dict(order_id=key[0], operation_instance_id=key[1], operation_id=source["operation_id"],
                   unit_id=uid, resource_ids=resources, locked=bool(fact), release_s=clocks["end_s"],
                   visit_index=source.get("visit_index", 1), route_version=source.get("route_version", ""),
                   **clocks, **extra)


def _rows(wire, plan, facts):
    roles = {r["resource_id"]: r["role"] for r in wire["resources"]}
    stages = {}
    for rid, sequence in plan.flow_result["stages"].items():
        for raw in sequence:
            key = rid, raw["unit"], raw["start_s"], raw["end_s"]
            if key in stages:
                raise ValueError("Repeated flow stage witness")
            stages[key] = raw
    for op in plan.operations:
        rid, = op.resource_ids
        raw = stages.pop((rid, op.unit_id, op.start_s, op.end_s))
        stage = roles[rid]
        if (op.operation_id not in (stage, f"{stage}/{op.unit_id}")
                or raw.get("operation_instance_id", op.operation_instance_id) != op.operation_instance_id):
            raise ValueError("Resource and operation instance disagree with the flow witness")
        row = dict(order_id=op.order_id, unit_id=op.unit_id, operation_id=stage,
                   operation_instance_id=op.operation_instance_id, visit_index=op.visit_index,
                   route_version=op.route_version, resource_ids=[rid], start_s=op.start_s, end_s=op.end_s,
                   release_s=op.end_s, locked=(op.order_id, op.operation_instance_id) in facts)
        if "slot_id" in raw:
            if raw["slot_id"] != op.slot_id or raw["segment_id"] != op.segment_id:
                raise ValueError("Inconsistent physical slot binding")
            row.update(slot_id=op.slot_id, segment_id=op.segment_id, **{k: raw[k] for k in _SETUP})
        if raw["setup_s"] and not row["locked"]:
            row["setup_start_s"] = op.start_s - raw["setup_s"]
        yield row
    if stages:
        raise ValueError("Flow stage is missing from the approved projection")
    yield from _outside(wire, set(plan.order_ids), facts)


def _marriages(wire, routes):
    result = {}
    for kit in wire.get("assemblies", ()):
        options = [r for r in routes[kit["parent_unit_id"]]
                   if kit["operation_id"] in (r["operation_id"], r["operation_instance_id"])
                   and kit.get("operation_instance_id", r["operation_instance_id"]) == r["operation_instance_id"]]
        if len(options) != 1:
            raise ValueError("Ambiguous assembly intake visit")
        for slot in kit["slots"]:
            for uid in slot["bound_unit_ids"]:
                if uid in result:
                    raise ValueError("Duplicate component transfer")
                result[uid] = options[0]
    return result


def _transfers(wire, rows, facts, transit):
    routes = defaultdict(list)
    for row in rows:
        routes[row["unit_id"]].append(row)
    buffers = wire.get("buffers", ())
    marriages = _marriages(wire, routes)
    cut = _second(wire, wire["as_of"])
    for unit in wire["units"]:
        uid = unit["unit_id"]
        path = list(routes[uid])
        if uid in marriages:
            path.append(marriages[uid])
        opening = [b for b in buffers if uid in b["occupants"]]
        if len(opening) > 1:
            raise ValueError("Duplicate physical opening occupancy")
        if unit.get("status") in ("hold", "scrapped"):
            continue
        pending = next((r for r in path if not r["locked"]), None)
        if opening:
            if pending is None or pending["resource_ids"][0] not in opening[0]["downstream_ids"]:
                raise ValueError("Missing withdrawal for opening occupant")
            yield opening[0], uid, None, None, pending
        for before, after in pairwise(path):
            if after["locked"]:
                continue
            zones = [b for b in buffers if before["resource_ids"][0] in b["upstream_ids"]
                     and after["resource_ids"][0] in b["downstream_ids"]]
            if not zones:
                continue
            zone, = zones
            if facts.get(_key(before), {}).get("state") == "completed":
                if opening and opening[0] is zone and after is pending:
                    continue
                pos = unit.get("current_position") or {}
                if pos.get("kind") != "station" or pos["ref_id"] not in before["resource_ids"]:
                    raise ValueError("Completed transfer lacks a physical opening location")
                arrival = cut
            else:
                arrival = before["end_s"] + (zone.get("min_lag_s", 0) if transit else 0)
            yield zone, uid, arrival, before, after


def _ledger(zone, transfers, transit):
    if zone["kind"] == "soak_rack":
        raise ValueError("Unmodelled flow soak rack")
    stock = _Inventory(zone)
    arrivals, departures = defaultdict(list), defaultdict(list)
    for uid, at, before, after in transfers:
        if before is not None:
            arrivals[at].append((uid, before))
        departures[after["start_s"]].append((uid, after))
    waiting = deque()
    for at in sorted(arrivals.keys() | departures.keys()):
        waiting.extend(sorted(arrivals[at], key=lambda item: (item[1]["start_s"], item[0])))
        due = sorted(departures[at], key=lambda item: (_key(item[1]), item[0]))
        # Completions may fill free positions. A full lane needs a withdrawal first.
        while waiting or due:
            if waiting and stock.count < zone["capacity"]:
                uid, row = waiting.popleft()
                if transit and zone.get("min_lag_s") and at != row["end_s"] + zone["min_lag_s"]:
                    raise ValueError("No physical slot at planned transport arrival")
                if not (transit and zone.get("min_lag_s")):
                    row["release_s"] = at
                yield stock.admit(uid, row, at)
                continue
            if not due:
                break
            available = next((i for i, (uid, _) in enumerate(due) if any(uid in lane for lane in stock.lanes.values())), None)
            if available is None:
                raise ValueError("No admitted unit for a scheduled withdrawal")
            uid, row = due.pop(available)
            yield stock.withdraw(uid, row, at)
    if waiting:
        raise ValueError("Plan ended with blocked flow transfers")


def flow_reference(wire, plan):
    """Return the two projections for a plan whose certificate has already been verified."""
    if wire["plant"]["planning_model"] != "flow_sequence" or not plan.feasible:
        raise ValueError("Expected a feasible flow plan")
    facts = _index(r for r in wire.get("executions", ()) if r["state"] in ("running", "completed"))
    rows = sorted(_rows(wire, plan, facts), key=lambda r: (r["start_s"], _key(r)))
    indexed = _index(rows)
    statuses = {u["unit_id"]: u.get("status") for u in wire["units"]}
    for key, fact in facts.items():
        if key not in indexed and statuses.get(fact["unit_id"]) not in ("hold", "scrapped"):
            raise ValueError("Unprojected MES flow visit")
    transfers = defaultdict(list)
    transit = not wire.get("assemblies") and not routed_units(wire["units"], True)
    for zone, uid, at, before, after in _transfers(wire, rows, facts, transit):
        transfers[zone["buffer_id"]].append((uid, at, before, after))
    moves = [event for zone in wire.get("buffers", ()) for event in _ledger(zone, transfers[zone["buffer_id"]], transit)]
    return dict(operations=rows, buffer_events=sorted(moves, key=lambda event: event["at_s"]))
