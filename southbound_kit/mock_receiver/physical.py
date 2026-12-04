"""Validate physical positions, component bindings and the net stock ledger."""

from collections import Counter

from .validation import ValidationError


def check(ok, path, message):
    if not ok:
        raise ValidationError(path, message)


def stock(materials, orders, ops):
    supplies, warehouse_kinds, uoms, claims = {}, {}, {}, Counter()
    for i, row in enumerate(materials["supplies"]):
        at = f"$.materials.supplies[{i}]"
        sid, kind, item = row["supply_id"], row["warehouse_kind"], row["item_id"]
        check(sid not in supplies, at + ".supply_id", "供应账重复")
        supplies[sid] = row
        check(warehouse_kinds.setdefault(row["warehouse_id"], kind) == kind, at, "仓库类型不一致")
        check(uoms.setdefault(item, row["stock_uom"]) == row["stock_uom"], at, "库存单位不一致")
        incoming = row.get("incoming_quantity", 0)
        check(not (incoming and row["on_hand"]), at, "在途与在库须分行核算")
        physical = row["on_hand"] - row["reserved"] - row["blocked"]
        available = max(0, physical + incoming) if kind == "source" else 0
        check(row["available"] == available, at + ".available", "可用量与净额不符")
        check(row["issued_unconsumed"] <= (max(0, physical) if kind == "wip" else 0),
              at + ".issued_unconsumed", "已领未耗用超过有效在制余额")
        if row.get("order_id"):
            check(row["order_id"] in orders, at + ".order_id", "找不到绑定订单")
        if row.get("operation_id"):
            check(row["operation_id"] in ops, at + ".operation_id", "找不到绑定工序")
    demands = set()
    for i, row in enumerate(materials["requirements"]):
        at = f"$.materials.requirements[{i}]"
        check(row["demand_id"] not in demands, at + ".demand_id", "重复需求")
        demands.add(row["demand_id"])
        check(uoms.setdefault(row["item_id"], row["stock_uom"]) == row["stock_uom"], at, "需求单位不一致")
        check(all(warehouse_kinds.get(k, "source") == "source" for k in row["allowed_warehouse_ids"]),
              at + ".allowed_warehouse_ids", "需求只能从授权源仓领用")
        satisfied = row.get("consumed_quantity", 0)
        for claim in row.get("wip_claims", []):
            s = supplies.get(claim["supply_id"])
            check(s and s["warehouse_kind"] == "wip" and s["item_id"] == row["item_id"]
                  and all(not s.get(k) or s[k] == row.get(k) for k in ("order_id", "operation_id")),
                  at + ".wip_claims", "在制余额绑定不符")
            claims[s["supply_id"]] += claim["quantity"]
            check(claims[s["supply_id"]] <= s["issued_unconsumed"], at + ".wip_claims", "重复占用在制余额")
            satisfied += claim["quantity"]
        check(row["satisfied_quantity"] == satisfied and row["quantity"] + satisfied == row["gross_quantity"],
              at + ".quantity", "毛需求、已满足量与未满足量不平衡")


def lanes(buffers, units):
    positions = {}
    for i, b in enumerate(buffers):
        at = f"$.buffers[{i}].lanes"
        seen, capacity, listed = set(), 0, []
        for j, lane in enumerate(b["lanes"]):
            loc = f"{at}[{j}]"
            check(lane["lane_id"] not in seen, loc, "车道标识重复")
            seen.add(lane["lane_id"])
            capacity += lane["capacity"]
            previous = -1
            for entry in lane["units"]:
                uid, index = entry["unit_id"], entry["position_index"]
                check(entry["entered_at"] is not None or (b.get("position_basis") == "logical_projection"
                      and uid in b.get("opening_occupants", b["occupants"])), loc, "入库时间缺失")
                check(previous < index < lane["capacity"], loc, "槽位未排序、重复或超过容量")
                check(uid in units and uid not in positions, loc, "单件缺失或占用多个槽位")
                positions[uid] = dict(kind="buffer", ref_id=b["buffer_id"], lane_id=lane["lane_id"],
                                      position_index=index)
                listed.append(uid)
                previous = index
        check(capacity == b["capacity"] and sorted(listed) == sorted(b["occupants"]), at, "车道容量或在库清单不平衡")
        policy = b["resequence_policy"]
        check(policy["allow_resequence"] or policy["max_swap_window"] == 0, at, "禁止调序时交换窗口须为零")
    return positions


def physical(snapshot, units, resources, ops):
    buffer_positions = lanes(snapshot["buffers"], units)
    for i, unit in enumerate(units.values()):
        at = f"$.units[{i}]"
        uid, p = unit["unit_id"], unit["current_position"]
        if p and p["kind"] == "station":
            check(p["ref_id"] in resources and uid not in buffer_positions, at + ".current_position", "工位位置冲突")
        else:
            check(p == buffer_positions.get(uid), at + ".current_position", "单件和车道槽位不符")
        path, current = set(), uid
        while current:
            check(current in units and current not in path, at + ".parent_unit_id", "父单件断链或成环")
            path.add(current)
            current = units[current]["parent_unit_id"]
    bindings, operations = set(), set()
    for i, binding in enumerate(snapshot["assemblies"]):
        at = f"$.assemblies[{i}]"
        parent, operation = binding["parent_unit_id"], binding["operation_id"]
        check(parent in units and operation in ops and operation in units[parent]["route"],
              at, "找不到合装目标或合装工序")
        check((parent, operation) not in operations, at, "合装需求重复")
        operations.add((parent, operation))
        slots, ready = set(), True
        for slot in binding["slots"]:
            ids = slot["bound_unit_ids"]
            check(slot["slot_id"] not in slots and len(ids) <= slot["quantity"], at, "合装槽冲突")
            slots.add(slot["slot_id"])
            ready &= len(ids) == slot["quantity"]
            for child in ids:
                unit = units.get(child)
                check(unit and child not in bindings and unit["parent_unit_id"] == parent
                      and unit["unit_kind"] == "subassembly"
                      and unit["attributes"].get("item_id") in slot["compatible_types"], at, "子件绑定断链或不兼容")
                bindings.add(child)
                ready &= unit["status"] == "normal"
        check(binding["kitting_ready"] == ready, at + ".kitting_ready", "齐套标志与有效绑定不符")
