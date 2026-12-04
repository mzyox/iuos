"""Construct expected physical handoff movements from the certified unit routes."""
from collections import deque
import json

from iuos.domain import canonical_json
from ._job_reference import _batch


def hybrid_reference(wire, plan):
    rows = _batch(wire, plan)
    for row, op in zip(rows["operations"], plan.operations, strict=True):
        row["slot_id"] = op.slot_id
    rows["handoffs"] = json.loads(canonical_json(plan.flow_result["handoffs"]))
    events = rows["buffer_events"]
    queue = deque()
    capacity = wire["buffers"][0]["capacity"]

    def emit(edge, kind, at):
        events.append(dict(kind=kind, handoff_id=edge["handoff_id"], lot_id=edge["lot_id"],
                           buffer_id=edge["buffer_id"], at_s=at, quantity_after=len(queue)))

    def withdraw():
        edge = queue.popleft()
        emit(edge, "buffer_exit", edge["withdrawn_s"])

    for edge in rows["handoffs"]:
        admission = edge["available_s"]
        while queue and queue[0]["withdrawn_s"] <= admission:
            withdraw()
        if len(queue) >= capacity or edge["withdrawn_s"] < admission:
            raise ValueError("Impossible transfer occupancy")
        queue.append(edge)
        emit(edge, "buffer_enter", admission)
        if edge["withdrawn_s"] == admission:
            if queue[0] is not edge:
                raise ValueError("Immediate withdrawal bypasses older material")
            withdraw()
    while queue:
        withdraw()
    return rows
