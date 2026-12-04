"""Describe confirmed MES locations and distinguish reconstructed aggregate queues."""

from datetime import datetime


def physical_view(view, cfg):
    units = {u["unit_id"]: u for u in view["units"]}
    for unit in units.values():
        metadata = cfg.get("unit_metadata", {}).get(unit["unit_id"], {})
        unit.update(unit_kind=metadata.get("unit_kind", "primary"), status=metadata.get("status", unit.get("status", "normal")),
                    parent_unit_id=metadata.get("parent_unit_id"), current_position=unit.get("current_position"), position_revision=0)
        unit["attributes"].update(metadata.get("attributes", {}))
    for row in view["executions"]:
        uid = row.get("unit_id")
        if not uid:
            possible = [u["unit_id"] for u in units.values() if u["order_id"] == row["order_id"] and u["unit_kind"] == "primary"]
            uid = possible[0] if len(possible) == 1 else None
        if uid in units and row["state"] == "running" and row.get("actual_starts_at") and row.get("resource_id"):
            row["unit_id"] = uid
            units[uid]["current_position"] = dict(kind="station", ref_id=row["resource_id"],
                                                  lane_id=None, position_index=None)
    for b in view["buffers"]:
        if "lanes" not in b:
            _aggregate(b, view)
        for lane in b["lanes"]:
            for entry in lane["units"]:
                unit = units[entry["unit_id"]]
                unit["current_position"] = dict(kind="buffer", ref_id=b["buffer_id"], lane_id=lane["lane_id"],
                                                position_index=entry["position_index"])
                unit["position_basis"] = b.get("position_basis", "confirmed")
    view["assemblies"] = list(cfg.get("assemblies", ()))


def _aggregate(buffer, view):
    key, arrivals = buffer["buffer_id"], {}
    for event in view.get("buffer_events", []):
        if event["buffer_id"] == key and event["kind"] == "buffer_enter":
            uid = event["unit_id"]
            if event["occurred_at"] == view["plant"]["shift_start"] and uid in buffer.get("opening_occupants", ()):
                arrivals.setdefault(uid, None)
            else:
                arrivals[uid] = event["occurred_at"]
    ordered = sorted(buffer["occupants"], key=lambda uid: (bool(arrivals.get(uid)),
                     datetime.fromisoformat(arrivals[uid]).timestamp() if arrivals.get(uid) else 0, uid))
    lane = dict(lane_id="aggregate", capacity=buffer["capacity"], units=[
        dict(unit_id=uid, position_index=i, entered_at=arrivals.get(uid)) for i, uid in enumerate(ordered)])
    buffer.update(lanes=[lane], position_basis="logical_projection")
    buffer.setdefault("kind", "random_access")
    # ERP aggregate balances carry no order of removal. Physical lane policies come from the plant.
    if buffer["kind"] == "random_access":
        buffer.setdefault("resequence_policy", dict(allow_resequence=True, max_swap_window=len(view["units"])))
    else:
        buffer.setdefault("resequence_policy", dict(allow_resequence=False, max_swap_window=0))
