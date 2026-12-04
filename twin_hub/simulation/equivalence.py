"""P.3 independent no-disturbance replay on a complete physical visit projection.

The reference carries the full cut binding, selected_order_ids, every visit (including
locked history and unselected work), ordered buffer_events and material_lot_allocations.
All reference seconds are measured from shift_start. Simulation zero is as_of.
A release_s is when blocking ends. setup_start_s is optional. Buffer events are
ordered within each buffer, including all zero-dwell transitions at one second.
The caller supplies an already projected assembly cut and per-visit plan. No
candidate completion, setup or release time is supplied to the forward engine.
"""

from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json

from southbound_kit.mock_receiver.wire import operation_instance_id
from twin_hub.common import second

from .engine import simulate_track
from .batch_equivalence import compare_batch
from .discrete import extensions
from .lot_claims import validate_claims
from .slot_routes import visit_tree
from .trace_guard import Storage, check_horizon, check_isolated, check_scope, integer as _integer, outside_key


_KEY = ("order_id", "operation_instance_id")
_VISIT = (*_KEY, "unit_id", "operation_id", "visit_index", "route_version", "resource_ids")
_CLOCK = ("start_s", "end_s", "release_s")
_MOVE = (*_KEY, "kind", "buffer_id", "lane_id", "unit_id", "position_index", "at_s", "quantity_after")
_ERRORS = (ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError)


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def cut_binding(snapshot):
    """Freeze all wire data, including opening occupancy, MES facts and kit bindings."""
    cut = {key: deepcopy(snapshot[key]) for key in ("snapshot_id", "as_of", "revisions")}
    if not cut["snapshot_id"] or not isinstance(cut["revisions"], dict):
        raise ValueError("Missing snapshot identity or revisions")
    cut["sha256"] = sha256(_canonical(snapshot).encode()).hexdigest()
    return cut


def _key(row):
    return tuple(row[name] for name in _KEY)


def _visit(row):
    if type(row["locked"]) is not bool or _integer(row["visit_index"]) < 1:
        raise ValueError("Invalid visit identity")
    resources = row["resource_ids"]
    if not isinstance(resources, (list, tuple)) or not resources or len(set(resources)) != len(resources):
        raise ValueError("Expected distinct physical resources")
    return (*_key(row), row["unit_id"], row["operation_id"], row["visit_index"], row["route_version"],
            tuple(sorted(row["resource_ids"])), row["locked"], row.get("slot_id"), row.get("segment_id"))


def _operations(rows, offset):
    result = {}
    for row in rows:
        key = _key(row)
        if key in result:
            raise ValueError(f"Duplicate visit {key}")
        start, end, release = (_integer(row[k]) + offset for k in _CLOCK)
        if not start <= end <= release:
            raise ValueError(f"Invalid clocks for {key}")
        result[key] = (_visit(row), start, end, release)
    if not result:
        raise ValueError("Empty projection")
    return result


def _instance(row):
    return row.get("operation_instance_id") or operation_instance_id(
        row["operation_id"], row["unit_id"], row.get("visit_index", 1))


def _claims(rows):
    # Legacy non-reentrant tracks omit the default instance on issue records.
    return sorted(_canonical(dict(row, operation_instance_id=_instance(row))) for row in rows)


def _check_outside(cut, ref):
    check_scope(cut, ref["selected_order_ids"])
    selected = set(ref["selected_order_ids"])
    outside = {_key(r): r for r in ref["operations"] if r["order_id"] not in selected}
    shift = second(cut["plant"]["shift_start"])
    seen = set()
    for row in cut.get("schedules", ()):
        if row["order_id"] in selected:
            continue
        key, uid = outside_key(cut, row)
        if key in seen or key not in outside:
            raise ValueError(f"Duplicate or missing unselected allocation {key}")
        seen.add(key)
        plan = outside[key]
        if plan["locked"]:
            continue  # The simulator checks the MES history in place of a superseded APS row.
        for side in ("start", "end"):
            at = row.get(side + "_s")
            stamp = row.get(side + "s_at")
            if stamp and second(stamp) - shift != plan[side + "_s"]:
                raise ValueError(f"Shifted unselected allocation {key}")
            if (at is not None or not stamp) and _integer(at) != plan[side + "_s"]:
                raise ValueError(f"Shifted unselected allocation {key}")
        if (any(row.get(k) != plan.get(k) for k in ("slot_id", "segment_id"))
                or any(k in row and row[k] != plan[k] for k in ("route_version", "visit_index", "release_s"))
                or uid != plan["unit_id"] or row["operation_id"] != plan["operation_id"]
                or sorted(row["resource_ids"]) != sorted(plan["resource_ids"])):
            raise ValueError(f"Reassigned unselected allocation {key}")
    if any(not row["locked"] and key not in seen for key, row in outside.items()):
        raise ValueError("Missing frozen outside schedule")


def _validate(cut, ref):
    fields = {"selected_order_ids", "binding", "operations", "buffer_events", "material_lot_allocations"}
    if extensions(cut) and "total_cost" in ref:
        fields.add("total_cost")
        _integer(ref["total_cost"])
    if set(ref) != fields:
        raise ValueError("Expected a complete, undisturbed reference")
    _check_outside(cut, ref)
    if ref["binding"] != cut_binding(cut):
        raise ValueError("Snapshot binding mismatch")
    if cut["plant"]["planning_model"] not in ("flow_sequence", "discrete_job_shop"):
        raise ValueError("Unsupported planning model")
    slotted, discrete = bool(cut.get("topology", {}).get("slots")), extensions(cut)
    if discrete and set(ref["selected_order_ids"]) != {o["order_id"] for o in cut["orders"]}:
        raise ValueError("Complete discrete order scope required")
    if cut.get("protocol_version", "1.0") not in ("1.0", "1.1") or (cut.get("topology") and not slotted):
        raise ValueError("Unsupported version or topology")
    extra = {"slot_id", "segment_id"} if slotted else set()
    for row in (*cut.get("schedules", ()), *cut.get("executions", ()),
                *(u.get("current_position") or {} for u in cut["units"])):
        if {"slot_id", "batch_id", "segment_id", "handoff_id"}.intersection(row) - extra:
            raise ValueError("Unmodelled resource identity")
    for buf in cut.get("buffers", ()):
        occupants = buf["occupants"]
        physical = [entry["unit_id"] for lane in buf["lanes"] for entry in lane["units"]]
        if (len(set(occupants)) != len(occupants) or sorted(occupants) != sorted(physical)
                or len(occupants) > _integer(buf["capacity"])
                or _integer(buf.get("initial_occupancy", len(occupants))) != len(occupants)):
            raise ValueError("Inconsistent opening inventory")
        if not discrete and (buf.get("intake_limit") or buf.get("intake_window_s")):
            raise ValueError("Unsupported intake window")
    for op in cut["processes"]["operations"]:
        if set(op.get("parameters", {})) - {"max_wait_s", "transfer_s", "resource_cycle_s", "setup_attribute"}:
            raise ValueError("Unsupported operation parameter")
    parents = {r["resource_id"] for r in cut.get("topology", {}).get("slots", ())}
    setup = {"setup_from", "setup_to", "setup_s", "setup_cost"}
    for row in ref["operations"]:
        fields = extra if parents.intersection(row["resource_ids"]) else set()
        if discrete and "energy_cost" in row:
            _integer(row["energy_cost"])
            fields = fields | {"energy_cost"}
        if (fields or discrete) and setup.intersection(row):
            _integer(row["setup_s"])
            _integer(row["setup_cost"])
            fields = fields | setup
        if set(row).difference(_VISIT, _CLOCK, fields, {"locked", "setup_start_s"}) or not fields <= row.keys():
            raise ValueError("Unsupported reference operation field")
    for row in ref["buffer_events"]:
        if set(row) != set(_MOVE):
            raise ValueError("Incomplete or unsupported transfer")
        for k in ("position_index", "at_s", "quantity_after"):
            _integer(row[k])


def _expected_events(cut, operations, rows, offset):
    isolated = _quarantined(cut)
    held = {_key(r) for r in cut.get("executions", ()) if r.get("unit_id") in isolated and r["state"] == "running"}
    events, finishes = Counter(), {}
    members = {}
    if extensions(cut):
        for u in cut["units"]:
            members.setdefault(u["order_id"], []).append(u["unit_id"])
    for row in rows:
        identity, start, end, release = operations[_key(row)]
        if members:
            for uid in members[row["order_id"]]:
                visit = _visit(dict(row, unit_id=uid))
                events["operation_start", visit, start] += 1
                events["operation_complete", visit, end] += 1
                if "setup_start_s" in row:
                    events["setup_start", visit, _integer(row["setup_start_s"]) + offset] += 1
                finishes[uid] = max(finishes.get(uid, release), release)
            continue
        events["operation_start", identity, start] += 1
        if _key(row) not in held:
            events["operation_complete", identity, end] += 1
        if "setup_start_s" in row:
            setup = _integer(row["setup_start_s"]) + offset
            if setup >= start:
                raise ValueError("Setup must precede processing")
            events["setup_start", identity, setup] += 1
        uid = row["unit_id"]
        if uid not in isolated:
            finishes[uid] = max(finishes.get(uid, release), release)
    events.update(("unit_complete", uid, at) for uid, at in finishes.items())
    return events


def _observed_events(cut, track, offset):
    storage = Storage(cut)
    travel = {b["buffer_id"]: b.get("min_lag_s", 0) for b in cut.get("buffers", ())
              if cut["plant"]["planning_model"] == "flow_sequence" and not cut.get("assemblies")
              and b["kind"] in ("fifo_lane", "multi_lane", "random_access")}
    opening = {_key(r) for r in track["operations"] if r["locked"] and r["end_s"] <= 0}
    released = {_key(r): r["release_s"] for r in track["operations"]}
    events, moves = Counter(), {}
    started, completed = set(), set()
    active, finished = set(), set()
    for row in track["events"]:
        kind, uid, at = row["kind"], row["unit_id"], _integer(row["offset_s"])
        if kind == "unit_complete":
            if _visit(row) not in completed or released[_key(row)] != at:
                raise ValueError("Unit completion precedes operation completion")
            events[kind, uid, at] += 1
        elif kind in ("operation_start", "operation_complete", "setup_start"):
            if kind == "operation_start":
                started.add(_visit(row))
                active.add(_key(row))
            if kind == "operation_complete":
                if _visit(row) not in started:
                    raise ValueError("Completion precedes processing")
                completed.add(_visit(row))
                finished.add(_key(row))
            events[kind, _visit(row), at] += 1
        elif kind in ("buffer_enter", "buffer_exit"):
            bid = row["buffer_id"]
            if kind == "buffer_enter":
                duration = 0 if _key(row) in opening else travel.get(bid, 0)
                if _key(row) not in finished or released[_key(row)] + duration != at:
                    raise ValueError("Buffer admission does not match release and transport")
            elif _key(row) in active:
                raise ValueError("Withdrawal follows start")
            quantity = storage.apply(row)
            move = {k: row[k] for k in _MOVE[:-2]}
            move.update(at_s=at-offset, quantity_after=quantity)
            moves.setdefault(bid, []).append(move)
        else:
            raise ValueError(f"Unknown simulation event {kind}")
    return events, moves


def _quarantined(cut):
    if not cut.get("topology", {}).get("slots"):
        return set()
    return {u["unit_id"] for u in cut["units"] if u["status"] in ("hold", "scrapped")}


def _dispatch_scope(cut, track):
    isolated = _quarantined(cut)
    if not isolated:
        return track
    retain = visit_tree(cut)
    if not retain:
        check_isolated(cut, track, isolated, _visit)
    rows = []
    for row in track["operations"]:
        if row["unit_id"] in isolated:
            if not retain or not row["locked"]:
                continue
            # The approval clock is a reservation. Quarantine never produces a completion event.
            if "reservation_end_s" in row:
                row = dict(row, end_s=row["reservation_end_s"], release_s=row["reservation_end_s"])
        rows.append(row)
    events = [r for r in track["events"] if retain or r["unit_id"] not in isolated]
    return dict(track, operations=rows, events=events)


def _compare(cut, ref, track, offset, operations, expected):
    check_horizon(cut, track, offset)
    if "total_cost" in ref and ref["total_cost"] != track.get("total_cost"):
        return dict(field="total_cost", expected=ref["total_cost"], observed=track.get("total_cost"))
    track = _dispatch_scope(cut, track)
    observed = _operations(track["operations"], 0)
    if observed != operations:
        for key in sorted(observed.keys() | operations.keys()):
            if observed.get(key) != operations.get(key):
                return dict(field="operations", key=key, expected=operations.get(key), observed=observed.get(key))
    by_key = {_key(row): row for row in track["operations"]}
    for row in ref["operations"]:
        if "energy_cost" in row and row["energy_cost"] != by_key[_key(row)].get("energy_cost"):
            return dict(field="energy_cost", key=_key(row))
        if "setup_cost" in row and any(row[k] != by_key[_key(row)].get(k) for k in (
                "setup_from", "setup_to", "setup_s", "setup_cost")):
            return dict(field="setup", key=_key(row))
    actual, moves = _observed_events(cut, track, offset)
    if actual != expected:
        return dict(field="events", missing=list((expected-actual).elements()), extra=list((actual-expected).elements()))
    by_buffer = {}
    for row in ref["buffer_events"]:
        by_buffer.setdefault(row["buffer_id"], []).append(row)
    if moves != by_buffer:
        return dict(field="buffer_events", expected=by_buffer, observed=moves)
    if _claims(track["material_lot_allocations"]) != _claims(ref["material_lot_allocations"]):
        return dict(field="material_lot_allocations")


def verify_no_disturbance(snapshot, reference):
    """Return fail-closed diagnostic evidence. A mismatch alone does not attribute fault."""
    category = "input_projection"
    try:
        cut, ref = deepcopy(snapshot), deepcopy(reference)
        if cut["plant"]["planning_model"] == "hybrid_plant" or cut.get("topology", {}).get("batches"):
            return compare_batch(cut, ref, cut_binding(cut))
        _validate(cut, ref)
        offset = second(cut["plant"]["shift_start"]) - second(cut["as_of"])
        rows = ref["operations"]
        operations = _operations(rows, offset)
        expected = _expected_events(cut, operations, rows, offset)
        pins = validate_claims(cut, rows, ref["material_lot_allocations"])
        hints = [{k: row[k] for k in (*_VISIT, "start_s", "slot_id", "segment_id") if k in row}
                 for row in rows if not row["locked"]]
        category = "simulation"
        track = simulate_track(cut, hints, {}, pins, trace_transfers=True)
        delta = _compare(cut, ref, track, offset, operations, expected)
        if delta:
            return dict(passed=False, category="trace_mismatch", difference=delta,
                        possible_causes=["input_projection", "model", "simulation"])
        return dict(passed=True, category="equivalent", shift_offset_s=offset, binding=ref["binding"],
                    visits=len(rows), buffer_events=len(ref["buffer_events"]))
    except _ERRORS as exc:
        return dict(passed=False, category=category, reason=str(exc))
