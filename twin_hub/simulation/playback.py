"""Reconstruct an integral-second forecast frame from the cut and track-local evidence."""

from copy import deepcopy
from itertools import chain

from southbound_kit.mock_receiver.topology import normalized_resources

from .metrics import measure


def _buffers(snapshot, events, at):
    buffers = []
    for source in snapshot["buffers"]:
        row = {k: deepcopy(source[k]) for k in ("buffer_id", "kind", "capacity", "occupants", "upstream_ids",
                                                "downstream_ids", "min_lag_s", "resequence_policy") if k in source}
        row["lanes"] = [dict(lane_id=lane["lane_id"], capacity=lane["capacity"], units=[
            {k: e.get(k) for k in ("unit_id", "position_index", "entered_at")} for e in lane["units"]])
            for lane in source["lanes"]]
        buffers.append(row)
    indexed = {b["buffer_id"]: b for b in buffers}
    lanes = {(b["buffer_id"], lane["lane_id"]): lane for b in buffers for lane in b["lanes"]}
    for e in events:
        if e["offset_s"] > at:
            break
        if e["offset_s"] < 0 or e["kind"] not in ("buffer_enter", "buffer_exit"):
            continue
        bid, uid = e["buffer_id"], e["unit_id"]
        buffer, lane = indexed[bid], lanes[bid, e["lane_id"]]
        if e["kind"] == "buffer_enter":
            lane["units"].append({k: e[k] for k in ("unit_id", "position_index", "entered_at")})
            buffer["occupants"].append(uid)
        else:
            lane["units"] = [r for r in lane["units"] if r["unit_id"] != uid]
            buffer["occupants"].remove(uid)
        if buffer["kind"] in ("fifo_lane", "multi_lane"):
            for index, entry in enumerate(lane["units"]):
                entry["position_index"] = index
        else:
            lane["units"].sort(key=lambda r: r["position_index"])
    for b in buffers:
        b.update(occupancy=len(b["occupants"]), evidence_kind="simulated")
    return buffers


def _stations(snapshot, raw, at):
    rows = {r["resource_id"]: dict(resource_id=r["resource_id"], capacity=r["capacity"], shift_quota=r["shift_quota"],
                                   state="idle", occupants=[], evidence_kind="simulated")
            for r in normalized_resources(snapshot)}
    for resource in snapshot["resources"]:
        if "layout" in resource:
            rows[resource["resource_id"]]["layout"] = deepcopy(resource["layout"])
    priority = {"idle": 0, "starved": 1, "setup": 2, "running": 3, "blocked": 4, "down": 5}
    reservation_reasons = {"interrupted": "unavailable_co_resource", "setup_wait": "awaiting_co_resource_setup"}
    prefix = "terminal_" if at == raw["end_s"] else ""
    for span in chain(raw[prefix + "intervals"], raw[prefix + "reservations"]):
        if not span["start_s"] <= at < span["end_s"]:
            continue
        row, state = rows[span["resource_id"]], span["state"]
        if state in ("running", "blocked", "setup", "held", "interrupted", "setup_wait"):
            occupant = {k: span[k] for k in ("unit_id", "operation_id", "state", "operation_instance_id",
                                               "visit_index", "route_version", "batch_id", "segment_id", "slot_id", "phase") if k in span}
            if "member_unit_ids" in span:
                row["occupants"].extend(dict(occupant, unit_id=uid, operation_instance_id=iid) for uid, iid in
                                        zip(span["member_unit_ids"], span["member_instance_ids"], strict=True))
            else:
                row["occupants"].append(occupant)
        if state in ("held", "interrupted", "setup_wait"):
            state = "blocked"
        if priority[state] > priority[row["state"]]:
            row["state"] = state
            row["reason"] = span.get("reason", reservation_reasons.get(span["state"]))
    return list(rows.values())


def _units(snapshot, raw, at, buffers, stations):
    rows = {u["unit_id"]: dict(unit_id=u["unit_id"], order_id=u["order_id"], unit_kind=u["unit_kind"],
                               status=u["status"], current_position=_opening_position(u["current_position"]),
                               evidence_kind="simulated") for u in snapshot["units"]}
    for e in raw["events"]:
        if e["offset_s"] > at:
            break
        kind = e["kind"]
        if kind in ("operation_complete", "buffer_exit", "unit_complete"):
            row = rows[e["unit_id"]]
            # A historical completion cannot supersede the frozen cut's physical location.
            if e["offset_s"] >= 0:
                row["current_position"] = None
            if kind == "unit_complete":
                row["route_complete"] = True
    for b in buffers:
        for lane in b["lanes"]:
            for entry in lane["units"]:
                rows[entry["unit_id"]]["current_position"] = dict(kind="buffer", ref_id=b["buffer_id"],
                    lane_id=lane["lane_id"], position_index=entry["position_index"], evidence_kind="simulated")
    locations = {}
    for station in stations:
        for job in station["occupants"]:
            for member in raw.get("order_members", {}).get(job["unit_id"], [job["unit_id"]]):
                locations.setdefault(member, []).append(station["resource_id"])
    for uid, ids in locations.items():
        rows[uid]["current_position"] = dict(kind="station", ref_id=ids[0], resource_ids=ids,
                                             evidence_kind="simulated")
    return list(rows.values())


def _opening_position(position):
    if position is None:
        return None
    return {**{k: position[k] for k in ("kind", "ref_id", "lane_id", "position_index") if k in position},
            "evidence_kind": "simulated"}


def frame(snapshot, raw, offset):
    metrics, details = measure(snapshot, raw, offset)
    at = min(offset, raw["end_s"])
    buffers = _buffers(snapshot, raw["events"], at)
    stations = _stations(snapshot, raw, at)
    units = _units(snapshot, raw, at, buffers, stations)
    return dict(mode="what_if", evidence_kind="simulated", stations=stations, buffers=buffers, units=units,
                metrics=metrics, current_wip=details["current_wip"], waits=details["waits"],
                material_shortages=[d for w in details["waits"] if w["reason"] == "material_wait"
                                    for d in w["details"]])
