"""Emit confirmed station and buffer movements from the isolated line's integer clock."""

from datetime import datetime


def issue(model, unit, kind, op, **where):
    seed = model.push["station_event"]
    packet = {k:v for k,v in seed.items() if k not in ("resource_id","buffer_id")}
    packet.update(kind=kind, unit_id=unit["unit_id"], order_id=unit["order_id"], operation_id=op,
                  completed_quantity=int(kind=="operation_complete"), **where)
    model.record("station_event",packet)


def position(unit, kind=None, ref=None, lane=None, index=None):
    unit["current_position"] = (dict(kind=kind,ref_id=ref,lane_id=lane,position_index=index) if kind else None)
    unit["position_revision"] += 1


def can_release(model, unit, operation, buffer, resource):
    if resource["state"] == "fault" or unit["status"] != "normal":
        return False
    quota = resource.get("shift_quota")
    if quota is not None and sum(row.get("resource_id") == resource["resource_id"] and row["state"] != "scheduled"
                                 for row in model.state["executions"]) >= quota:
        return False
    if operation == "assembly":
        bindings = [b for b in model.state["assemblies"] if b["parent_unit_id"] == unit["unit_id"]]
        if any(not b["kitting_ready"] for b in bindings):
            return False
        if "glass-roof" in unit["options"] and model.seconds < model.state["materials"]["supplies"][0]["available_s"]:
            return False
    if not buffer:
        return True
    lane = next(l for l in buffer["lanes"] if l["lane_id"]==unit["current_position"]["lane_id"])
    entry = next((row for row in lane["units"] if row["unit_id"]==unit["unit_id"]), None)
    if entry is None or entry != lane["units"][0]:
        return False
    return (datetime.fromisoformat(model.time()) - datetime.fromisoformat(entry["entered_at"])).total_seconds() >= buffer["min_lag_s"]


def start(model, unit, operation, machine, buffers):
    p = unit["current_position"]
    buffer = buffers.get(p["ref_id"]) if p else None
    if not can_release(model,unit,operation,buffer,machine):
        return False
    if buffer:
        lane = next(l for l in buffer["lanes"] if l["lane_id"] == p["lane_id"])
        entries = lane["units"]
        entries.pop(0)
        buffer["occupants"].remove(unit["unit_id"])
        buffer["occupancy"] = len(entries)
        for i,entry in enumerate(entries):
            if entry["position_index"] != i:
                entry["position_index"] = i
                other = model.index[entry["unit_id"]]
                position(other, "buffer", buffer["buffer_id"], lane["lane_id"], i)
        issue(model,unit,"buffer_exit",operation,buffer_id=buffer["buffer_id"])
    rid = machine["resource_id"]
    position(unit,"station",rid)
    issue(model,unit,"operation_start",operation,resource_id=rid)
    row = dict(execution_id=unit["unit_id"]+"/"+operation, order_id=unit["order_id"],operation_id=operation,
               unit_id=unit["unit_id"],resource_id=rid,state="running",actual_starts_at=model.time(),
               completed_quantity=0)
    model.state["executions"].append(row)
    model.in_progress[rid] = row
    machine["state"] = "running"
    return True


def finish(model, machines, buffers, operations):
    for rid, row in list(model.in_progress.items()):
        unit, op = model.index[row["unit_id"]], row["operation_id"]
        runtime = (datetime.fromisoformat(model.time())-datetime.fromisoformat(row["actual_starts_at"])).total_seconds()
        if runtime < operations[op]["duration_s"]:
            continue
        buffer = next((b for b in buffers.values() if rid in b["upstream_ids"]),None)
        if buffer and len(buffer["occupants"]) >= buffer["capacity"]:
            continue
        issue(model,unit,"operation_complete",op,resource_id=rid)
        row.update(state="completed",actual_ends_at=model.time(),completed_quantity=1)
        machines[rid]["state"] = "idle"
        model.next_step[unit["unit_id"]] += 1
        del model.in_progress[rid]
        position(unit)
        if buffer:
            lane = min((l for l in buffer["lanes"] if len(l["units"]) < l["capacity"]),
                       key=lambda l:(len(l["units"]),l["lane_id"]))
            index = len(lane["units"])
            buffer["occupants"].append(unit["unit_id"])
            buffer["occupancy"] = len(buffer["occupants"])
            lane["units"].append(dict(unit_id=unit["unit_id"],position_index=index,entered_at=model.time()))
            position(unit,"buffer",buffer["buffer_id"],lane["lane_id"],index)
            issue(model,unit,"buffer_enter",op,buffer_id=buffer["buffer_id"])


def tick(model):
    machines = {r["resource_id"]:r for r in model.state["resources"]}
    buffers = {b["buffer_id"]: b for b in model.state["buffers"]}
    ops = {op["operation_id"]:op for op in model.state["processes"]["operations"]}
    finish(model,machines,buffers,ops)
    for machine in machines.values():
        if machine["state"] != "idle":
            continue
        for unit in model.state["units"]:
            step = model.next_step[unit["unit_id"]]
            if unit["unit_kind"] != "primary" or step >= len(unit["route"]):
                continue
            p = unit["current_position"]
            if p and p["kind"] == "station":
                continue
            operation = unit["route"][step]
            if machine["role"] == operation and start(model,unit,operation,machine,buffers):
                break
    if model.state["executions"]:
        from .model import fingerprint
        for order in {row["order_id"] for row in model.state["executions"]}:
            rows = [r for r in model.state["executions"] if r["order_id"] == order]
            model.state["revisions"]["execution:"+order] = fingerprint(rows)

