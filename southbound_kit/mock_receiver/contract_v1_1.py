"""Additional constraints for negotiated v1.1 reads and prerequisite transactions."""

from collections import Counter, defaultdict
from datetime import datetime

from .physical import check
from .topology import validate_topology


def unique(rows, field, path):
    keys = set()
    for i, row in enumerate(rows):
        check(row[field] not in keys, f"{path}[{i}].{field}", "标识重复")
        keys.add(row[field])
    return keys


def _visits(snapshot, topology):
    visits, routes, owners = {}, [], {}
    for i, unit in enumerate(snapshot["units"]):
        path = f"$.units[{i}].operation_instances"
        details = unit.get("operation_instances", [])
        check(len(details) == len(unit["route"]), path, "须逐访问声明实例")
        route = []
        for j, visit in enumerate(details):
            key = visit.get("operation_instance_id")
            check(key and key not in visits and visit.get("unit_id") == unit["unit_id"]
                  and visit.get("visit_index") and visit.get("route_version")
                  and visit["route_version"] == unit.get("route_version", visit["route_version"]),
                  f"{path}[{j}]", "访问身份缺失、重复或不一致")
            visits[key] = {**visit, "order_id": unit["order_id"]}
            route.append(key)
        routes.append(route)
    for i, segment in enumerate(topology["segments"]):
        for key in segment["operation_instance_ids"]:
            check(key in visits and key not in owners, f"$.topology.segments[{i}]", "访问缺失或归属重复")
            owners[key] = segment["segment_id"]
    check(visits.keys() == owners.keys(), "$.topology.segments", "存在未分段的访问")
    return visits, owners, routes


def _handoffs(snapshot, topology, owners, routes):
    buffers = {b["buffer_id"] for b in snapshot["buffers"]}
    required = {(a, b) for route in routes for a, b in zip(route, route[1:]) if owners[a] != owners[b]}
    edges = set()
    unique(topology["handoffs"], "lot_id", "$.topology.handoffs")
    for i, row in enumerate(topology["handoffs"]):
        path = f"$.topology.handoffs[{i}]"
        a, b = row["source_instance_id"], row["target_instance_id"]
        check(a in owners and b in owners and owners[a] != owners[b], path, "交接须跨越两个已知工段")
        check(row["buffer_id"] in buffers, path + ".buffer_id", "交接缓冲不存在")
        for field in ("output_quantity", "input_quantity"):
            check(row[field] == row["quantity"], path + "." + field, "交接数量不守恒")
        check(row["available_s"] >= row["transfer_s"], path + ".available_s", "可用时刻早于转移")
        check((a, b) not in edges, path, "跨段交接重复")
        edges.add((a, b))
    check(required <= edges, "$.topology.handoffs", "路线缺少跨段交接")


def _assignments(snapshot, visits, owners, slots, batches):
    for i, unit in enumerate(snapshot["units"]):
        position = unit.get("current_position") or {}
        if "slot_id" in position:
            check(position["kind"] == "station" and slots.get(position["slot_id"]) == position["ref_id"],
                  f"$.units[{i}].current_position.slot_id", "工位槽与父设备不符")
    for field in ("schedules", "executions", "buffer_events"):
        for i, row in enumerate(snapshot.get(field, ())):
            path = f"$.{field}[{i}]"
            key = row.get("operation_instance_id")
            check(key in visits and all(row.get(k) == v for k, v in visits[key].items()),
                  path, "记录缺少完整访问身份或与切面不符")
            check(row.get("segment_id") == owners[key], path + ".segment_id", "工段归属不符")
            resources = row.get("resource_ids", [row.get("resource_id")])
            if "slot_id" in row:
                check(row["slot_id"] in slots and slots[row["slot_id"]] in resources,
                      path + ".slot_id", "槽与父设备不符")
            if "batch_id" in row:
                check(key in batches and batches[key]["batch_id"] == row["batch_id"]
                      and batches[key]["resource_id"] in resources, path + ".batch_id", "批成员或设备不符")


def _slot_windows(slot, path):
    for index, (start, end) in enumerate(slot.get("unavailable_windows", ())):
        check(datetime.fromisoformat(start) < datetime.fromisoformat(end),
              f"{path}.unavailable_windows[{index}][1]", "槽停机结束须晚于开始")
    for index, row in enumerate(slot.get("reservations", ())):
        loc = f"{path}.reservations[{index}]"
        check(all(v.strip() for v in row.values()), loc, "槽预留标识不能为空")
        check((row["effect"] == "mes_window") == ("execution_id" in row), loc, "槽预留实绩引用不完整")
        check(datetime.fromisoformat(row["starts_at"]) < datetime.fromisoformat(row["ends_at"]),
              loc + ".ends_at", "槽预留结束须晚于开始")


def _reserved(slots, path, snapshot=None):
    rows = [(slot, row, f"{path}[{i}].reservations[{j}]") for i, slot in enumerate(slots)
            for j, row in enumerate(slot.get("reservations", ()))]
    if not rows:
        return
    seen, occupied = set(), defaultdict(list)
    if snapshot:
        topology = snapshot["topology"]
        check(snapshot["consistency"] == "revision_checked" and snapshot["plant"]["planning_model"] == "flow_sequence"
              and len(topology["segments"]) == 1 and not topology["batches"] and not topology["handoffs"],
              path, "槽预留只适用于有版本凭证的单段混流")
        local = {u["unit_id"] for u in snapshot["units"]}
        held = [u for u in snapshot["units"] if u["status"] in ("hold", "scrapped")]
        blocked = {(u.get("current_position") or {}).get("slot_id") for u in held}
        blocked.update(r.get("slot_id") for r in snapshot["executions"] if r["state"] == "running"
                       and any(u["unit_id"] == r["unit_id"] for u in held))
    for slot, row, loc in rows:
        key, uid, sid = row["reservation_id"], row["unit_id"], slot["slot_id"]
        check(key not in seen, loc + ".reservation_id", "重复槽预留")
        seen.add(key)
        a, b = datetime.fromisoformat(row["starts_at"]), datetime.fromisoformat(row["ends_at"])
        for group in (("slot", sid), ("unit", uid)):
            occupied[group].append((a, b, loc))
        if not snapshot:
            continue
        check(snapshot["revisions"].get("slot_reservation:" + key) == row["revision"], loc + ".revision", "槽预留版本不符")
        if row["effect"] == "capacity_only":
            check(uid not in local and sid not in blocked, loc, "外部占用与本班实物冲突")
        else:
            matches = [r for r in snapshot["executions"] if r["execution_id"] == row["execution_id"]]
            check(len(matches) == 1, loc, "实绩引用缺失或重复")
            rec = matches[0]
            check(rec.get("slot_id") == sid and rec.get("resource_id") == slot["resource_id"]
                  and rec.get("unit_id") == uid and rec.get("actual_starts_at")
                  and datetime.fromisoformat(rec["actual_starts_at"]) == a, loc, "实绩身份或开工时间不符")
            if rec["state"] == "completed":
                check(rec.get("actual_ends_at") and datetime.fromisoformat(rec["actual_ends_at"]) == b, loc, "实绩结束不符")
            else:
                check(rec["state"] == "running" and not rec.get("actual_ends_at") and rec.get("starts_at")
                      and rec.get("ends_at") and datetime.fromisoformat(rec["starts_at"]) == a
                      and datetime.fromisoformat(rec["ends_at"]) == b, loc, "在制批准窗不符")
    for entries in occupied.values():
        entries.sort()
        for earlier, later in zip(entries, entries[1:]):
            check(earlier[1] <= later[0], later[2], "实物或槽位存在重叠预留")


def _topology(snapshot):
    topology = snapshot["topology"]
    for field, ident in (("slots", "slot_id"), ("batches", "batch_id"), ("segments", "segment_id"),
                         ("handoffs", "handoff_id")):
        unique(topology[field], ident, "$.topology." + field)
    models = {s["planning_model"] for s in topology["segments"]}
    model = snapshot["plant"]["planning_model"]
    check(len(models) == 2 if model == "hybrid_plant" else models == {model},
          "$.topology.segments", "工段策略与厂区规划模型不一致")
    visits, owners, routes = _visits(snapshot, topology)
    _handoffs(snapshot, topology, owners, routes)
    for i, slot in enumerate(topology["slots"]):
        _slot_windows(slot, f"$.topology.slots[{i}]")
    slots = {s["slot_id"]: s["resource_id"] for s in topology["slots"]}
    capacity = {r["resource_id"]: r.get("capacity", 1) for r in snapshot["resources"]}
    counts = Counter(slots.values())
    check(all(capacity.get(rid) == count for rid, count in counts.items()),
          "$.topology.slots", "槽数与设备容量不符")
    batches = {}
    for i, batch in enumerate(topology["batches"]):
        path = f"$.topology.batches[{i}]"
        check(batch["resource_id"] in capacity, path + ".resource_id", "生产批设备缺失")
        if "cycle" in batch:
            from .batch_contract import check_batch
            check_batch(batch, path, capacity, snapshot, visits)
        for key in batch["member_instance_ids"]:
            check(key in visits and key not in batches, path + ".member_instance_ids", "批成员缺失或重复")
            batches[key] = batch
    _assignments(snapshot, visits, owners, slots, batches)
    _reserved(topology["slots"], "$.topology.slots", snapshot)


def _prerequisite(payload):
    row = payload["payload"]
    required = {"order:" + row["order_id"]}
    if payload["target"] == "inventory_reservation":
        required.add("inventory:" + "/".join(row[k] for k in ("warehouse_id", "material_id", "lot_id")))
    else:
        old, new = row["previous_child_unit_id"], row["new_child_unit_id"]
        check((old is None) == (row["binding_policy"] == "unbound") and new not in (old, row["unit_id"]),
              "$.payload.new_child_unit_id", "原绑定、策略或新子件冲突")
        required.add("assembly:" + row["operation_instance_id"] + "/" + row["slot_id"])
        required.update("unit:" + uid for uid in (old, new) if uid)
    check(required <= payload["expected_revisions"].keys(), "$.expected_revisions", "缺少受影响对象的版本")


def check_contract(name, payload):
    if name == "resource_slot":
        _slot_windows(payload, "$")
        _reserved([payload], "$")
    elif name == "topology":
        for i, slot in enumerate(payload["slots"]):
            _slot_windows(slot, f"$.slots[{i}]")
        _reserved(payload["slots"], "$.slots")
    elif name == "health":
        unique(payload["target_capabilities"], "target", "$.target_capabilities")
    elif name == "snapshot":
        for i, row in enumerate(payload["telemetry"]):
            check(row.get("poll_stale_seconds", 1) > 0, f"$.telemetry[{i}].poll_stale_seconds",
                  "Telemetry freshness must be positive")
        if "topology" in payload:
            validate_topology(payload, require_business_evidence=False)
            _topology(payload)
        else:
            rows = [*payload["schedules"], *payload["executions"], *payload.get("buffer_events", ())]
            rows.extend(u.get("current_position") or {} for u in payload["units"])
            check(not any(row.keys() & {"slot_id", "batch_id", "segment_id"} for row in rows),
                  "$.topology", "访问扩展要求声明拓扑")
        for i, row in enumerate(payload.get("inventory_reservations", ())):
            check(row["remaining_quantity"] <= row["value"]["quantity"],
                  f"$.inventory_reservations[{i}].remaining_quantity", "余量超过预留数量")
    elif name == "compensation":
        for field in ("target", "plant_namespace"):
            check(payload.get(field) == payload["receipt"].get(field), "$.receipt." + field, "补偿与回执不匹配")
    elif name == "commit" and payload["target"] in ("assembly_binding", "inventory_reservation"):
        _prerequisite(payload)
