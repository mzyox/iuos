"""Independently compare protocol constraints with the immutable IR and planner inputs."""

from collections.abc import Mapping
from dataclasses import asdict, replace
from datetime import UTC, datetime

from iuos.domain import OperationalState, Resource6RNode, ResourceDimension, canonical_json, sha256_hex
from iuos.domain.fidelity import FidelityError, require_fidelity
from iuos.domain.telemetry import latest_telemetry, observed_resource
from iuos.domain.topology import SourcedGraph, TopologyGraph, DiscreteGraph, TimedBatchGraph
from iuos.domain.canonical import _normalize
from iuos.domain.discrete_extensions import discrete_wire

from ._fidelity_projections import graph_projection, source_projection
from iuos.domain.instances import instance_fields
from ._fidelity_operations import catalog, operation, routed
from ._fidelity_locks import graph_locks, source_locks


def _utc(stamp):
    value = datetime.fromisoformat(stamp)
    if value.utcoffset() is None or value.microsecond:
        raise ValueError(f"Constraint timestamp must identify a whole-second instant: {stamp}")
    return value.astimezone(UTC)


def _relative(stamp, origin):
    return int((_utc(stamp) - origin).total_seconds())


def _index(rows, key):
    result = {}
    for row in rows:
        identity = key(row)
        if identity in result:
            raise FidelityError("Duplicate constraint identity", missing_constraints=({"duplicate": identity},))
        result[identity] = row
    return result


def _logistic_row(row, kind):
    data = dict(row)
    # Protocol IDs, warehouse permissions, and slot bindings are sets. Routes and
    # arbitrary parameter arrays keep their original sequence.
    for key in ("options", "upstream_ids", "downstream_ids", "allowed_warehouse_ids",
                "compatible_types", "bound_unit_ids", "wip_claims"):
        if key in data:
            data[key] = sorted(data[key], key=canonical_json)
    for key in ("lanes", "slots", "units"):
        if key in data:
            data[key] = sorted((_logistic_row(r, key) for r in data[key]), key=canonical_json)
    if data.get("entered_at"):
        data["entered_at"] = _utc(data["entered_at"]).isoformat()
    if kind == "material_requirements":
        data.setdefault("consume_at", "start")
    return data


def _logistics(buffers, requirements, supplies, units, assemblies, rules):
    result = {}
    for kind, rows, key in (("buffers", buffers, "buffer_id"), ("material_requirements", requirements, "demand_id"),
                            ("material_supplies", supplies, "supply_id"), ("units", units, "unit_id")):
        result[kind] = _index((_logistic_row(r, kind) for r in rows), lambda r: r[key])
    result["assemblies"] = _index((_logistic_row(r, "assemblies") for r in assemblies),
                                  lambda r: canonical_json((r["parent_unit_id"], r["operation_id"])))
    result["flow_rules"] = dict(rules)
    if "sliding_window_caps" in rules:
        result["flow_rules"]["sliding_window_caps"] = sorted(rules["sliding_window_caps"], key=canonical_json)
    return result


def _resource(row):
    windows = sorted(tuple(_utc(s).isoformat() for s in pair) for pair in row.get("unavailable_windows", ()))
    return dict(resource_id=row["resource_id"], role=row["role"], groups=sorted(row.get("groups", ())),
                capabilities=sorted(row.get("capabilities", ())), capacity=row.get("capacity", 1), shift_quota=row.get("shift_quota"),
                dimension=row.get("dimension", "equipment"), telemetry_required=row.get("telemetry_required", True),
                native_state=row["native_state"], state=row["state"],
                initial_setup=row.get("initial_setup", ""), max_run=row.get("max_run"), unavailable_windows=windows)


def _wire_state(value):
    return OperationalState.DEGRADED if value in ("fault", "unknown") else OperationalState(value)


def _source_resources(view, graph, limit):
    # Check the observations on this cut before using them to derive availability.
    # Heartbeat timestamps must not enter the stable planning digest.
    expected = [(r["resource_id"], _utc(r["observed_at"]), _wire_state(r["state"]), r["metrics"].get("spindle_temp_c"))
                for r in view["telemetry"] if r.get("evidence_kind") != "inferred"]
    actual = [(s.resource_id, _utc(s.observed_at), s.state, s.measurements.get("spindle_temp_c")) for s in graph.telemetry]
    if expected != actual:
        raise FidelityError("Telemetry differs from the source cut",
                            missing_constraints=({"path": ("telemetry",), "reason": "changed"},))
    latest = latest_telemetry(graph.telemetry)
    for row in view["resources"]:
        rid = row["resource_id"]
        native = Resource6RNode(rid, ResourceDimension(row.get("dimension", "equipment")), row["role"],
                                state=_wire_state(row.get("state", "unknown")),
                                telemetry_required=row.get("telemetry_required", True))
        effective = observed_resource(native, latest.get(rid), limit)
        yield _resource(dict(row, native_state=native.state, state=effective.state))


def _supply(row, origin):
    result = dict(row)
    seconds = _relative(result.pop("available_at"), origin)
    if result.get("available_s", seconds) != seconds:
        raise FidelityError("Conflicting supply arrival times",
                            missing_constraints=({"supply_id": row["supply_id"], "available_s": seconds},))
    result["available_s"] = seconds
    return result


def _source_orders(view, origin, definitions):
    from iuos.domain.rework import routed_units
    result, operations, used = {}, {}, set()
    process = view["processes"]
    hybrid = view["plant"]["planning_model"] == "hybrid_plant"
    catalog = hybrid and not any("cycle" in b for b in view["topology"]["batches"])
    flow = (view["plant"]["planning_model"] == "flow_sequence" or catalog or view["assemblies"]
            or routed_units(view["units"], False))
    for row in view["orders"]:
        oid = row["order_id"]
        if flow:
            underlying = sorted(definitions)
            visits = {k: definitions[k] for k in underlying}
        else:
            unit = min((u for u in view["units"] if u["order_id"] == oid and u["unit_kind"] == "primary"),
                       key=lambda u: (u["status"] != "normal", u["unit_id"]))
            visits, underlying = routed(definitions, unit)
        used.update(underlying)
        operations[oid] = visits
        ops = list(visits)
        params = {**process.get("parameters", {}), **row.get("process_parameters", {})}
        due = _relative(row["due_at"], origin) if "due_at" in row else row["due_s"]
        if row.get("due_s", due) != due:
            raise FidelityError("Conflicting order deadlines", missing_constraints=({"order_id": oid, "due_s": due},))
        result[oid] = dict(operations=ops, parameters=params, due_s=due, quantity=row["quantity"],
                           tardiness_weight=row["tardiness_weight"])
    return result, operations, sorted(definitions.keys() - used)


def _source(view, graph, limit):
    process = view["processes"]
    plant = view["plant"]
    origin = _utc(plant["shift_start"])
    supplies = [_supply(row, origin) for row in view["materials"]["supplies"]]
    rules = {name: process[name] for name in ("sequence_setup", "run_length_bounds", "sliding_window_caps")}
    result = _logistics(view["buffers"], view["materials"]["requirements"], supplies, view["units"], view["assemblies"], rules)
    definitions = catalog(view)
    result["resources"] = _index(_source_resources(view, graph, limit), lambda r: r["resource_id"])
    result["orders"], result["operations"], unused = _source_orders(view, origin, definitions)
    result["unassigned_processes"] = []
    if unused or (not result["orders"] and process.get("parameters")):
        result["unassigned_processes"].append(dict(operations={k: definitions[k] for k in unused},
                                                   parameters=process.get("parameters", {})))
    result["plant"] = dict(shift_start=origin.isoformat(), plant_timezone=plant["plant_timezone"],
                           wall_clock_bound=plant.get("wall_clock_bound", False),
                           horizon_s=plant["horizon_s"], planning_model=plant["planning_model"])
    if view.get("protocol_version") == "1.1" and view.get("source_id", view["plant_namespace"]) != view["plant_namespace"]:
        result["source_id"] = view["source_id"]
    if discrete_wire(view) and "topology" not in view and not (view.get("inventory_reservations") or view.get("assembly_bindings")):
        result["buffer_events"] = view.get("buffer_events", ())
        result["resource_metrics"] = {r["resource_id"]: {k: float(v) for k, v in r.get("metrics", {}).items()
                                      if k in ("cycle_cost", "power_kw")} for r in view["resources"]}
    if ("topology" in view and plant["planning_model"] in ("hybrid_plant", "discrete_job_shop")
            and any("cycle" in b for b in view["topology"]["batches"])):
        result["batch_as_of"] = view["as_of"]
    if "topology" in view:
        result["topology"] = {**view["topology"], "slots": [
            {"initial_setup": "", "unavailable_windows": (), **row} for row in view["topology"]["slots"]]}
    if "topology" in view or view.get("inventory_reservations") or view.get("assembly_bindings"):
        for kind in ("inventory_reservations", "assembly_bindings", "buffer_events"):
            result[kind] = view.get(kind, ())
        result["plant"]["requires_warehouse_lock"] = plant.get("requires_warehouse_lock", False)
        result["materials_warehouse_lock"] = view["materials"].get("requires_warehouse_lock", False)
    if plant["planning_model"] != "hybrid_plant":
        result["projection"] = source_projection(view, supplies)
    result["locks"] = source_locks(view)
    return result


def _graph_operations(process):
    rows = (operation(dict(operation_id=op.operation_id, duration_s=op.duration_s, min_lag_s=op.min_lag_s,
                           required_roles=op.required_roles, required_capabilities=op.required_capabilities,
                           predecessor_ids=op.predecessor_ids, parameters=op.parameters, **instance_fields(op)))
            for op in process.operations)
    return _index(rows, lambda row: row["operation_instance_id"])


def _graph(graph):
    spec = graph.planning
    result = _logistics(graph.buffers, graph.material_requirements, graph.material_supplies, graph.units,
                        graph.assemblies, graph.flow_rules)
    result["operations"] = {}
    result["resources"] = {}
    for rid, resource in graph.resources.items():
        row = dict(resource_id=resource.resource_id, role=resource.role, groups=resource.groups,
                   native_state=graph.native_resource_states.get(rid), state=resource.state,
                   dimension=resource.dimension, telemetry_required=resource.telemetry_required,
                   capabilities=resource.capabilities, capacity=resource.capacity, shift_quota=resource.shift_quota, initial_setup=resource.initial_setup,
                   max_run=resource.max_run, unavailable_windows=resource.unavailable_windows)
        result["resources"][rid] = _resource(row)
    result["orders"] = {}
    for oid, order in graph.orders.items():
        proc = graph.processes[order.process_key]
        result["operations"][oid] = _graph_operations(proc)
        ids = list(result["operations"][oid])
        result["orders"][oid] = dict(operations=sorted(ids) if spec.flow else ids, parameters=proc.parameters,
                                     due_s=order.due_s, quantity=order.quantity, tardiness_weight=order.tardiness_weight)
    assigned = {order.process_key for order in graph.orders.values()}
    result["unassigned_processes"] = sorted(
        (dict(operations=_graph_operations(p), parameters=p.parameters)
         for k, p in graph.processes.items() if k not in assigned), key=canonical_json)
    result["plant"] = dict(shift_start=_utc(spec.shift_started_at).isoformat(), plant_timezone=spec.plant_timezone,
                           wall_clock_bound=spec.wall_clock_bound,
                           horizon_s=spec.horizon_s, planning_model="flow_sequence" if spec.flow else "discrete_job_shop")
    if isinstance(graph, SourcedGraph) and graph.source_id != graph.plant_namespace:
        result["source_id"] = graph.source_id
    if isinstance(graph, DiscreteGraph):
        result["buffer_events"] = graph.buffer_events
        result["resource_metrics"] = {k: {m: v for m, v in r.metrics.items() if m in ("cycle_cost", "power_kw")}
                                      for k, r in graph.resources.items()}
    if isinstance(graph, TopologyGraph):
        if graph.topology is not None:
            result["topology"] = _normalize(graph.topology)
        if isinstance(graph, TimedBatchGraph):
            result["batch_as_of"] = graph.batch_as_of
        result.update(inventory_reservations=graph.inventory_reservations, assembly_bindings=graph.assembly_bindings,
                      buffer_events=graph.buffer_events)
        result["plant"].update(planning_model=graph.planning_model, requires_warehouse_lock=graph.plant_warehouse_lock)
        result["materials_warehouse_lock"] = graph.materials_warehouse_lock
    if result["plant"]["planning_model"] != "hybrid_plant":
        result["projection"] = graph_projection(graph)
    result["locks"] = graph_locks(graph)
    return result


def _differences(source, normalized, path=()):
    if isinstance(source, Mapping) and isinstance(normalized, Mapping):
        for key in sorted(source.keys() | normalized.keys()):
            location = (*path, key)
            if key not in normalized:
                yield dict(path=location, expected=source[key], reason="missing")
            elif key not in source:
                yield dict(path=location, actual=normalized[key], reason="unexpected")
            else:
                yield from _differences(source[key], normalized[key], location)
    elif (isinstance(source, (tuple, list)) and isinstance(normalized, (tuple, list)) and path
          and path[0] in ("topology", "inventory_reservations", "assembly_bindings", "buffer_events")):
        for i in range(max(len(source), len(normalized))):
            if i >= len(normalized):
                yield dict(path=(*path, i), expected=source[i], reason="missing")
            elif i >= len(source):
                yield dict(path=(*path, i), actual=normalized[i], reason="unexpected")
            else:
                yield from _differences(source[i], normalized[i], (*path, i))
    elif canonical_json(source) != canonical_json(normalized):
        yield dict(path=path, expected=source, actual=normalized, reason="changed")


def _capacity_evidence(view, graph):
    rows = []
    plant = view["plant"]
    legacy_flow = (plant["planning_model"] == "flow_sequence" and view.get("protocol_version") == "1.0"
                   and plant.get("capacity_semantics") != "concurrent_v2")
    migrated = False
    for row in view["resources"]:
        slots = row.get("capacity", 1)
        if slots > 1 and legacy_flow and "shift_quota" not in row:
            rows.append({**row, "capacity": 1, "shift_quota": slots})
            migrated = True
        else:
            rows.append(row)
    expected = ("flow_resource_capacity_to_shift_quota",) if migrated else ()
    if expected != graph.legacy_migrations:
        raise FidelityError("Incorrect capacity migration evidence",
                            missing_constraints=({"path": ("legacy_migrations",), "expected": expected},))
    return {**view, "resources": rows}


def verify_input_fidelity(raw_view, graph, *, max_spindle_temp_c=78.0):
    """Return the graph with independent evidence, or report the exact missing/changed constraints."""
    require_fidelity(graph)
    try:
        source = _source(_capacity_evidence(raw_view, graph), graph, max_spindle_temp_c)
        normalized = _graph(graph)
    except FidelityError:
        raise
    except (KeyError, IndexError, TypeError, AttributeError, ValueError, OverflowError) as exc:
        raise FidelityError("Malformed constraint representation", missing_constraints=({"field": str(exc)},)) from exc
    before, after = sha256_hex(source), sha256_hex(normalized)
    if before != after:
        missing = tuple(_differences(source, normalized))
        raise FidelityError(f"Input fidelity failed at {missing[0]['path']}", missing_constraints=missing,
                            source_constraints_digest=before, normalized_constraints_digest=after)
    return replace(graph, source_constraints_digest=before, normalized_constraints_digest=after)
