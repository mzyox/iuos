"""Timeline anchors retain their original business times."""


def snapshot_anchors(store, state, at):
    sid = state["snapshot_id"]
    for buffer in state["buffers"]:
        if buffer["capacity"] and len(buffer["occupants"]) >= buffer["capacity"]:
            bid = buffer["buffer_id"]
            store.anchor(f"{sid}/buffer/{bid}", at, "buffer_full", bid)
    for row in state["assemblies"]:
        if not row["kitting_ready"]:
            uid = row["parent_unit_id"]
            store.anchor(f"{sid}/kit/{uid}/{row['operation_id']}", at, "marriage_shortage", uid)
    for s in state["telemetry"]:
        if s.get("alarm_code") or s["state"] == "fault":
            store.anchor(f"{sid}/alarm/{s['resource_id']}", at, "alarm", s["resource_id"])


def event_anchor(store, route, body, at):
    if route == "ingest/domain-events":
        store.anchor(body["event_id"], at, body["domain"], body["summary"])
    elif route == "ingest/telemetry":
        for sample in body["samples"]:
            if sample.get("alarm_code") or sample["state"] == "fault":
                rid = sample["resource_id"]
                store.anchor(body["event_id"] + "/" + rid, at, "alarm", rid)
