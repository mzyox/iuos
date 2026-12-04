"""Apply only confirmed MES movements. An unreported lane or slot stays unknown."""

from southbound_kit.mock_receiver.wire import operation_instance_id as default_id


def _leave_buffer(state, unit):
    position = unit["current_position"]
    if not position or position["kind"] != "buffer":
        return state
    buffers = []
    uid = unit["unit_id"]
    for buf in state["buffers"]:
        if buf["buffer_id"] == position["ref_id"]:
            occupants = [u for u in buf["occupants"] if u != uid]
            lanes = [dict(lane, units=[e for e in lane["units"] if e["unit_id"] != uid]) for lane in buf["lanes"]]
            buf = dict(buf, occupants=occupants, lanes=lanes, occupancy=len(occupants))
        buffers.append(buf)
    return dict(state, buffers=buffers)


def _enter_buffer(state, body):
    bid, uid = body["buffer_id"], body["unit_id"]
    position = dict(kind="buffer", ref_id=bid, lane_id=None, position_index=None)
    buffers = []
    for buf in state["buffers"]:
        if buf["buffer_id"] == bid:
            occupants = [u for u in buf["occupants"] if u != uid] + [uid]
            buf = dict(buf, occupants=occupants, occupancy=len(occupants))
            # v1 confirms the buffer. A full snapshot can subsequently identify the slot.
        buffers.append(buf)
    return dict(state, buffers=buffers), position


def _executions(state, body):
    start = body["kind"] == "operation_start"
    keys = ("order_id", "operation_id", "unit_id", "resource_id")
    delta = {k: body[k] for k in keys}
    instance = body.get("operation_instance_id") or default_id(body["operation_id"], body["unit_id"], body.get("visit_index", 1))
    delta.update({k: body[k] for k in ("operation_instance_id", "visit_index", "route_version") if k in body})
    delta.update(state="running" if start else "completed", completed_quantity=body["completed_quantity"])
    delta["actual_starts_at" if start else "actual_ends_at"] = body["occurred_at"]
    rows = list(state["executions"])
    matches = [i for i, row in enumerate(rows) if row["order_id"] == body["order_id"] and
               (row.get("operation_instance_id") or default_id(row["operation_id"], row.get("unit_id", ""),
                                                               row.get("visit_index", 1))) == instance]
    if matches:
        previous = rows[matches[-1]]
        locked = previous["state"] in ("completed", "running") or previous.get("actual_starts_at")
        frozen = ("operation_id", "unit_id", "route_version", "visit_index") + (("resource_id",) if locked else ())
        if any(previous[k] != body[k] for k in frozen if k in previous and k in body):
            raise ValueError("MES event changes a frozen operation identity or resource")
    if matches and (not start or rows[matches[-1]]["state"] != "completed"):
        rows[matches[-1]] = dict(rows[matches[-1]], **delta)
    else:
        rows.append(dict(delta, execution_id=body["event_id"]))
    return dict(state, executions=rows)


def station(state, body):
    units = list(state["units"])
    idx = next(i for i, u in enumerate(units) if u["unit_id"] == body["unit_id"])
    unit = units[idx]
    state = _leave_buffer(state, unit)
    position = None
    if body["kind"] == "buffer_enter":
        state, position = _enter_buffer(state, body)
    elif body["kind"] in ("operation_start", "operation_complete"):
        state = _executions(state, body)
        if body["kind"] == "operation_start":
            position = dict(kind="station", ref_id=body["resource_id"], lane_id=None, position_index=None)
    revision = unit["position_revision"] + int(position != unit["current_position"])
    units[idx] = dict(unit, current_position=position, evidence_kind="confirmed", position_revision=revision)
    return dict(state, units=units)
