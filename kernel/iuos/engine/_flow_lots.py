"""Resolve flow material requirements at their scheduled unit visit."""

from iuos.domain import sha256_hex
from iuos.domain.flow_instances import flow_key
from ._flow_stock import _quantity, _rows, _supplies, _text
from ._lot_model import Issue, Lot, constrain_lots


def flow_stock(scene):
    materials = scene.get("materials", {"supplies": [], "requirements": []})
    if not isinstance(materials, dict):
        raise ValueError("materials must be an object")
    accounts = _supplies(_rows(materials, "supplies"), scene)
    lots = [Lot(s["id"], s.get("item_id", s["item"]), s.get("warehouse_id", ""), s["available_s"], s["quantity"],
                s.get("order_id", ""), s.get("operation_id", ""), s["source_doc"], s["available_at"]) for rows in accounts.values() for s in rows]
    return _rows(materials, "requirements"), lots


def flow_issues(scene, requirements, times):
    historical = {flow_key(v["unit"], v["stage"]): v for v in scene.get("isolated_material_visits", ())}
    units = {u["id"]: u for u in scene["units"]}
    units.update((v["unit"]["id"], v["unit"]) for v in historical.values())
    times = {**times, **{key: (v["start_s"], v["end_s"]) for key, v in historical.items()}}
    units = sorted(units.values(), key=lambda u: u["id"])
    requested = {o["id"]: o.get("requested_quantity", 0) for o in scene["orders"]}
    for row in requirements:
        stage = _text(row, "stage")
        if stage != scene["stages"][-1]:
            raise ValueError("Material stage must be the final stage")
        mode = row.get("consume_at", "start")
        if mode not in ("start", "end"):
            raise ValueError("Material consume_at must be start or end")
        item, quantity = _text(row, "item"), _quantity(row)
        option = _text(row, "option") if "option" in row else None
        order = _text(row, "order_id") if "order_id" in row or not option else None
        selected = [u for u in units if flow_key(u, stage) in times and (not order or u["order"] == order)
                    and (not option or option in u.get("options", ()))]
        denominator = max(requested.get(order, 0), len(selected))
        amount, extra = divmod(quantity, denominator) if not option and selected else (quantity, 0)
        for i, unit in enumerate(selected):
            if not (count := amount + int(i < extra)):
                continue
            key = flow_key(unit, stage)
            yield Issue(row.get("demand_id") or "demand-" + sha256_hex(row), key[0], stage, key[1], unit["id"],
                        row.get("item_id", item), tuple(row.get("allowed_warehouse_ids", ("",))), count, mode,
                        times[key][int(mode == "end")])


def add_flow_lots(model, scene, times, assume):
    rows, lots = flow_stock(scene)
    return constrain_lots(model, flow_issues(scene, rows, times), lots, assume, "material_supply")
