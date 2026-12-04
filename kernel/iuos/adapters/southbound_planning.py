"""Map protocol stock balances and routing into existing flow/discrete planning inputs."""

from datetime import UTC, datetime
from graphlib import TopologicalSorter

from iuos.domain import InterStageBuffer, MaterialDemand, MaterialSupply, TimePhasedMaterials
from iuos.domain.flow import FlowBuffer, FlowLine, FlowMaterials, FlowSpec, FlowUnit, RunBounds, SetupChange, WindowCap
from iuos.domain.plant_time import plant_zone
from iuos.domain.rework import declared_route, REPAIR_STATES
from iuos.domain.instances import default_instance_id, instance_fields, instance_reference
from .southbound_records import assembly_view, operation_catalog, route_operations


def buffers(view):
    resources = {r["resource_id"]: r for r in view["resources"]}
    operations = view["processes"]["operations"]

    def stage(ids):
        if view["plant"]["planning_model"] == "flow_sequence":
            stages = {resources[rid]["role"] for rid in ids}
            if len(stages) != 1:
                raise ValueError("Flow buffer endpoints must belong to one physical stage")
            return stages.pop()
        matches = {op["operation_id"] for rid in ids for op in operations
                   if set(op["required_roles"]) & {rid, resources[rid]["role"], *resources[rid].get("groups", ())}
                   and set(op["required_capabilities"]) <= set(resources[rid].get("capabilities", ()))}
        if len(matches) != 1:
            raise ValueError("Buffer endpoints require an unambiguous operation")
        return matches.pop()

    for row in view["buffers"]:
        yield row, stage(row["upstream_ids"]), stage(row["downstream_ids"])


def stock_inputs(view):
    origin = datetime.fromisoformat(view["plant"]["shift_start"])
    stock = view["materials"]
    require_lock = stock.get("requires_warehouse_lock", False) or view["plant"].get("requires_warehouse_lock", False)
    demands = [dict(r, requires_warehouse_lock=require_lock or r.get("requires_warehouse_lock", False))
               for r in stock["requirements"] if r["quantity"]]

    def supply(r):
        item, wh = r["item_id"], r["warehouse_id"]
        return MaterialSupply(r["supply_id"], item, int((datetime.fromisoformat(r["available_at"]) - origin).total_seconds()),
                              r["available"], r["source_doc"], wh, wh, r.get("order_id", ""), r.get("operation_id", ""),
                              r.get("requires_warehouse_lock", False))

    return demands, tuple(supply(r) for r in stock["supplies"] if r["available"] and r["warehouse_kind"] == "source")


def inventory_inputs(view):
    rows, supplies = stock_inputs(view)
    demands = []
    for r in rows:
        wh = r["allowed_warehouse_ids"][0] if len(r["allowed_warehouse_ids"]) == 1 else ""
        if "option_code" not in r:
            counts = {r["order_id"]: r["quantity"]}
        else:
            counts = {}
            for u in view["units"]:
                if (r.get("order_id", u["order_id"]) == u["order_id"] and r["option_code"] in u["options"]
                        and r["operation_id"] in u["route"] and u["unit_kind"] == "primary"):
                    counts[u["order_id"]] = counts.get(u["order_id"], 0) + r["quantity"]
        demands.extend(MaterialDemand(oid, r["operation_id"], r["item_id"], qty, wh, r.get("consume_at", "start"),
                                      r["allowed_warehouse_ids"], r.get("option_code", ""), r["demand_id"],
                                      r["requires_warehouse_lock"]) for oid, qty in counts.items())
    return TimePhasedMaterials(demands, supplies)


def discrete_inputs(view):
    zones = tuple(InterStageBuffer(b["buffer_id"], up, down, b["capacity"], b["initial_occupancy"], b["min_lag_s"],
                                  b.get("intake_window_s", 0), b.get("intake_limit", 0), b["kind"], b["resequence_policy"])
                  for b, up, down in buffers(view))
    return inventory_inputs(view), zones


def _flow_materials(view, zone):
    demands, supplies = stock_inputs(view)
    if not demands and not supplies:
        return None
    arrivals = {r["supply_id"]: datetime.fromisoformat(r["available_at"]).astimezone(zone)
                for r in view["materials"]["supplies"]}
    return FlowMaterials(tuple(dict(**({"option": r["option_code"]} if "option_code" in r else {}),
                                    **({"order_id": r["order_id"]} if "order_id" in r else {}),
                                    stage=r["operation_id"], item=r["item_id"], item_id=r["item_id"], demand_id=r["demand_id"],
                                    allowed_warehouse_ids=sorted(r["allowed_warehouse_ids"]),
                                    requires_warehouse_lock=r["requires_warehouse_lock"],
                                    consume_at=r.get("consume_at", "start"), quantity=r["quantity"]) for r in demands),
                         tuple(dict(id=s.id, item=s.item, available_s=s.available_s,
                                    available_at=arrivals[s.id].time().isoformat(),
                                    available_timestamp=arrivals[s.id].astimezone(UTC).isoformat(timespec="seconds"),
                                    quantity=s.quantity, item_id=s.item,
                                    warehouse_id=s.warehouse_id, order_id=s.order_id, operation_id=s.operation_id,
                                    source_doc=s.source_doc, requires_warehouse_lock=s.requires_warehouse_lock) for s in supplies))


def _flow_buffer(row, upstream, downstream, shift, assembly):
    policy = row["resequence_policy"]
    single_slot = (row["kind"] == "fifo_lane" and row["capacity"] == 1
                   and not policy["allow_resequence"] and policy["max_swap_window"] == 0)
    opening = dict.fromkeys(row.get("opening_occupants", row["occupants"]))
    for lane in row["lanes"]:
        for entry in lane["units"]:
            if entry["unit_id"] in opening and entry["entered_at"]:
                instant = datetime.fromisoformat(entry["entered_at"])
                opening[entry["unit_id"]] = int(instant.timestamp() - shift.timestamp())
    return FlowBuffer(upstream, downstream, row["min_lag_s"], row["capacity"], row["initial_occupancy"],
                      row.get("intake_window_s", 0), row.get("intake_limit", 0), single_slot, row["kind"], policy, opening,
                      row["upstream_ids"] if assembly else (), row["downstream_ids"] if assembly else ())


def _flow_unit(raw, catalog, assembly=False):
    visits, _ = route_operations(raw, catalog)
    uid = raw["unit_id"]
    identities = ()
    if (assembly or raw.get("operation_instances") or raw.get("route_version") or any(
            op.route_version or op.visit_index != 1 or op.unit_id or op.operation_instance_id != op.operation_id
            for op in visits)):
        identities = []
        for op in visits:
            fields = instance_fields(op)
            if not op.unit_id and op.operation_instance_id == default_instance_id(op.operation_id, "", op.visit_index):
                fields["operation_instance_id"] = default_instance_id(op.operation_id, uid, op.visit_index)
            fields["unit_id"] = uid
            identities.append(dict(operation_id=op.operation_id, **fields))
    constraints = []
    for i, op in enumerate(visits):
        rules = dict(required_roles=sorted(op.required_roles), required_capabilities=sorted(op.required_capabilities),
                     min_lag_s=op.min_lag_s)
        if assembly:
            rules["predecessor_ids"] = sorted(op.predecessor_ids)
            if raw.get("operation_instances") or raw["route"][i] != op.operation_id:
                rules["declared_visit"] = True
            if "resource_cycle_s" in op.parameters:
                rules["resource_cycle_s"] = op.parameters["resource_cycle_s"]
        if "max_wait_s" in op.parameters:
            rules["max_wait_s"] = op.parameters["max_wait_s"]
            if i == 0 and op.predecessor_ids:
                rules["predecessor_min_lag_s"] = max((p.min_lag_s for p in catalog.values()
                    if p.unit_id in ("", uid) and (p.operation_instance_id in op.predecessor_ids
                                                   or p.operation_id in op.predecessor_ids)), default=0)
        constraints.append(rules)
    if raw["status"] in REPAIR_STATES and not declared_route(raw, (k for k, op in catalog.items() if k != op.operation_id)):
        identities = ()
    return FlowUnit(uid, raw["order_id"], tuple(op.operation_id for op in visits), raw["attributes"],
                    raw["options"], identities, constraints, raw["status"], raw["current_position"],
                    raw["unit_kind"], raw.get("parent_unit_id"))


def flow_inputs(view, orders):
    plant, processes = view["plant"], view["processes"]
    zone = plant_zone(plant["plant_timezone"])
    shift = datetime.fromisoformat(plant["shift_start"]).astimezone(zone)
    catalog = operation_catalog(view)
    edges = {i: sorted(instance_reference(catalog.values(), p) for p in catalog[i].predecessor_ids)
             for i in sorted(catalog)}
    stages = tuple(dict.fromkeys(catalog[i].operation_id for i in TopologicalSorter(edges).static_order()))
    ops = {op.operation_id: op for op in catalog.values()}
    assembly = assembly_view(view)
    units = tuple(_flow_unit(r, catalog, assembly) for r in view["units"])
    lines = {}
    for r in view["resources"]:
        stage, rid = r["role"], r["resource_id"]
        if stage not in ops:
            raise ValueError(f"Flow resource {rid} has no operation {stage}")
        cycles = ops[stage].parameters.get("resource_cycle_s", {})
        lines[rid] = FlowLine(stage, cycles.get(rid, ops[stage].duration_s), r.get("capacity", 1),
                              r.get("initial_setup", ""), r.get("capabilities", ()), r.get("max_run"), r.get("shift_quota"),
                              tuple(sorted(r.get("groups", ()))))
    setup = {stage: {a: {b: SetupChange(c["duration_s"], c.get("cost", 0)) for b, c in targets.items()}
                     for a, targets in sources.items()} for stage, sources in processes["sequence_setup"].items()}
    zones = {b["buffer_id"]: _flow_buffer(b, up, down, shift, assembly) for b, up, down in buffers(view)}
    bounds = {k: RunBounds(**v) for k, v in processes["run_length_bounds"].items()}
    for rid, line in lines.items():
        if line.max_run is not None:
            old = bounds.get(rid, RunBounds(1, line.max_run))
            bounds[rid] = RunBounds(old.minimum, min(old.maximum, line.max_run))
    caps = tuple(WindowCap(**r) for r in processes["sliding_window_caps"])
    return FlowSpec(plant["plant_namespace"], shift.date().isoformat(), shift.time().isoformat(), plant["plant_timezone"],
                    plant["horizon_s"], tuple(dict(id=o.order_id, quantity=o.quantity, due_s=o.due_s,
                                                   tardiness_weight=o.tardiness_weight) for o in orders.values()),
                    stages, units, lines, setup, bounds, caps, zones, _flow_materials(view, zone), {}, view["assemblies"])
