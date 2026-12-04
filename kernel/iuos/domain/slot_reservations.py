"""Bind a v1.1 capacity claim to one physical slot or to an existing MES window."""
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime

from .topology import _slot_outage


_KEYS = {"reservation_id", "revision", "unit_id", "starts_at", "ends_at", "effect"}


def _check_row(row, graph):
    if not isinstance(row, Mapping) or row.get("effect") not in ("capacity_only", "mes_window"):
        raise ValueError("Unknown slot reservation effect")
    extra = {"execution_id"} if row["effect"] == "mes_window" else set()
    if row.keys() != _KEYS | extra or any(not isinstance(v, str) or not v.strip() for v in row.values()):
        raise ValueError("Incomplete slot reservation evidence")
    if graph.version_tokens.get("slot_reservation:" + row["reservation_id"]) != row["revision"]:
        raise ValueError("Unconfirmed slot reservation revision")
    start, end = _slot_outage((row["starts_at"], row["ends_at"]))
    return datetime.fromisoformat(start), datetime.fromisoformat(end)


def _confirm(graph, slot, row, start, end):
    rec = graph.executions.get(row["execution_id"])
    if (not rec or rec.execution_id != row["execution_id"] or rec.unit_id != row["unit_id"]
            or rec.resource_id != slot.resource_id or rec.slot_id != slot.slot_id
            or rec.state not in ("running", "completed") or not rec.actual_starts_at
            or datetime.fromisoformat(rec.actual_starts_at) != start):
        raise ValueError("Slot reservation differs from its MES identity or start")
    if rec.state == "completed":
        if not rec.actual_ends_at or datetime.fromisoformat(rec.actual_ends_at) != end:
            raise ValueError("Slot reservation differs from its completed MES interval")
    elif (rec.actual_ends_at or not rec.starts_at or not rec.ends_at
          or datetime.fromisoformat(rec.starts_at) != start or datetime.fromisoformat(rec.ends_at) != end):
        raise ValueError("Slot reservation requires an exact approved running interval")


def validate_reservations(graph, slots):
    claims = [(slot, row) for slot in slots.values() for row in getattr(slot, "reservations", ())]
    if not claims:
        return
    if (graph.consistency != "revision_checked" or graph.planning_model != "flow_sequence"
            or len(graph.topology.segments) != 1 or graph.topology.batches or graph.topology.handoffs):
        raise ValueError("Slot reservations require one revision-checked flow segment")
    local = {u["unit_id"] for u in graph.units}
    isolated = {u["unit_id"] for u in graph.units if u["status"] in ("hold", "scrapped")}
    held = {(u.get("current_position") or {}).get("slot_id") for u in graph.units if u["unit_id"] in isolated}
    held.update(r.slot_id for r in graph.executions.values() if r.unit_id in isolated and r.state == "running")
    ids, spans = set(), defaultdict(list)
    for slot, row in claims:
        start, end = _check_row(row, graph)
        rid, uid, sid = row["reservation_id"], row["unit_id"], slot.slot_id
        if rid in ids:
            raise ValueError("Duplicate slot reservation identity")
        ids.add(rid)
        if row["effect"] == "mes_window":
            _confirm(graph, slot, row, start, end)
        elif uid in local or sid in held:
            raise ValueError("Capacity-only reservation conflicts with a local unit or held slot")
        for key in (("unit", uid), ("slot", sid)):
            spans[key].append((start, end))
    for windows in spans.values():
        windows.sort()
        if any(a[1] > b[0] for a, b in zip(windows, windows[1:])):
            raise ValueError("Overlapping authoritative unit or slot reservations")
