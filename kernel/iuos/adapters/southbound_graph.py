"""Build one immutable kernel graph from a single plane B snapshot."""

from dataclasses import replace
from datetime import UTC, datetime
from copy import deepcopy

from iuos.domain import ControlSnapshot, OperationalState, PlanningSpec, Resource6RNode, ResourceDimension, SemanticGraph
from iuos.domain import TelemetrySample
from math import isfinite
from iuos.domain.telemetry import latest_telemetry, observed_resource
from iuos.domain.plant_time import plant_zone
from iuos.domain.constraint_inputs import unsupported_constraints
from iuos.domain.capacity import FLOW_CAPACITY_MIGRATION, wire_capacity
from iuos.domain.topology import MaterialHandoff, ProductionBatch, ResourceSlot, Segment, Topology, TopologyGraph
from iuos.domain.topology import ReservedSlot, SourcedGraph, topology_rejections
from iuos.domain.topology_validation import validate_topology
from iuos.domain.strategy_coverage import COVERAGE_V11, COVERAGE_SLOTS, COVERAGE_DISCRETE
from iuos.domain.discrete_extensions import discrete_wire
from iuos.domain.topology import DiscreteGraph, TimedBatch, TimedBatchGraph
from iuos.domain.strategy_coverage import COVERAGE_BATCH, COVERAGE_HYBRID
from iuos.domain.hybrid_contract import hybrid_active, hybrid_issues
from iuos.domain.batch_contract import batch_active, batch_issues

from .southbound_fidelity import verify_input_fidelity
from .southbound_planning import discrete_inputs, flow_inputs
from .southbound_records import allocations, executions, selected, work


def _state(value):
    if value in ("fault", "unknown"):
        return OperationalState.DEGRADED
    return OperationalState(value)


def observations(view, stale_seconds):
    snapshots = tuple(ControlSnapshot(**selected(ControlSnapshot, r)) for r in view["control"])
    telemetry = []
    at = datetime.now(UTC)
    for row in view["telemetry"]:
        if row.get("evidence_kind") == "inferred":
            continue
        metrics = {**row["metrics"], "alarm_code": row["alarm_code"], "cycle_elapsed_s": row["cycle_elapsed_s"]}
        declared = row.get("poll_stale_seconds", metrics.get("poll_stale_seconds", stale_seconds))
        if type(declared) not in (float, int) or not isfinite(declared) or declared <= 0:
            raise ValueError("Invalid telemetry expiry interval")
        limit = min(stale_seconds, declared)
        age = (at - datetime.fromisoformat(row["observed_at"])).total_seconds()
        if not -120 <= age <= limit:
            metrics["stale"] = True
        telemetry.append(TelemetrySample(row["resource_id"], row["observed_at"], _state(row["state"]), metrics, limit))
    return tuple(telemetry), {r.resource_id: r for r in snapshots}


def _logistics(view):
    origin = datetime.fromisoformat(view["plant"]["shift_start"])
    supplies = []
    for source in view["materials"]["supplies"]:
        row = dict(source)
        instant = datetime.fromisoformat(row.pop("available_at"))
        row["available_s"] = int((instant - origin).total_seconds())
        supplies.append(row)
    return dict(buffers=view["buffers"], units=view["units"], assemblies=view["assemblies"],
                material_requirements=view["materials"]["requirements"], material_supplies=supplies,
                flow_rules={name: view["processes"][name] for name in
                            ("sequence_setup", "run_length_bounds", "sliding_window_caps")})


def read_topology(raw):
    kinds = dict(slots=ResourceSlot, batches=ProductionBatch, segments=Segment, handoffs=MaterialHandoff)
    if (not isinstance(raw, dict) or raw.keys() != kinds.keys()
            or any(not isinstance(rows, (tuple, list)) for rows in raw.values())):
        raise ValueError("Invalid topology fields")
    def decode(cls, row):
        if cls is ResourceSlot and "reservations" in row:
            return ReservedSlot(**row)
        return (TimedBatch if cls is ProductionBatch and "cycle" in row else cls)(**row)
    try:
        return Topology(**{key: tuple(decode(cls, row) for row in raw[key]) for key, cls in kinds.items()})
    except TypeError as exc:
        raise ValueError(f"Malformed topology: {exc}") from exc


def _extension(view):
    version = view.get("protocol_version", "1.0")
    model = view["plant"]["planning_model"]
    source = view.get("source_id", view["plant_namespace"])
    if not isinstance(source, str) or not source.strip():
        raise ValueError("Invalid snapshot source")
    if version not in ("1.0", "1.1") or view.get("schema_version", version) != version:
        raise ValueError("Unsupported snapshot version")
    if model not in ("flow_sequence", "discrete_job_shop", "hybrid_plant"):
        raise ValueError("Unknown planning model")
    bound = any({"slot_id", "batch_id", "segment_id"}.intersection(r)
                for r in (*view["schedules"], *view["executions"], *view.get("buffer_events", ())))
    located = any("slot_id" in (u.get("current_position") or {}) for u in view["units"])
    if "topology" not in view:
        if bound or located or model == "hybrid_plant":
            raise ValueError("Missing v1.1 topology")
        if not view.get("inventory_reservations") and not view.get("assembly_bindings"):
            if discrete_wire(view):
                return DiscreteGraph, dict(source_id=source, buffer_events=view.get("buffer_events", ()),
                                           constraint_coverage_version=COVERAGE_DISCRETE)
            if version == "1.1" and source != view["plant_namespace"]:
                return SourcedGraph, dict(source_id=source)
            return SemanticGraph, {}
    if version != "1.1":
        raise ValueError("Topology requires protocol v1.1")
    topology = read_topology(view["topology"]) if "topology" in view else None
    slotted = model == "flow_sequence" and topology and topology.slots
    timed = model in ("discrete_job_shop", "hybrid_plant") and topology and any(isinstance(b, TimedBatch) for b in topology.batches)
    extra = dict(batch_as_of=view["as_of"]) if timed else {}
    coverage = COVERAGE_BATCH if timed else COVERAGE_SLOTS if slotted else COVERAGE_V11
    if timed and model == "hybrid_plant":
        coverage = COVERAGE_HYBRID
    return (TimedBatchGraph if timed else TopologyGraph), dict(**extra, topology=topology, planning_model=model, source_id=source,
                               inventory_reservations=view.get("inventory_reservations", ()),
                               assembly_bindings=view.get("assembly_bindings", ()),
                               buffer_events=view.get("buffer_events", ()),
                               constraint_coverage_version=coverage,
                               plant_warehouse_lock=view["plant"].get("requires_warehouse_lock", False),
                               materials_warehouse_lock=view["materials"].get("requires_warehouse_lock", False))


def _translate(view, limit, stale_seconds):
    graph_type, extension = _extension(view)
    plant = view["plant"]
    orders, processes = work(view)
    flow = plant["planning_model"] == "flow_sequence"
    shift = datetime.fromisoformat(plant["shift_start"]).astimezone(plant_zone(plant["plant_timezone"]))
    spec = dict(plant_timezone=plant["plant_timezone"], shift_started_at=shift.isoformat(), horizon_s=plant["horizon_s"],
                wall_clock_bound=plant.get("wall_clock_bound", False))
    if plant["planning_model"] == "hybrid_plant":
        # Keep the authoritative materials, buffers, routes and clocks, without a legacy solver projection.
        planning = PlanningSpec(**spec)
    elif flow:
        planning = PlanningSpec(**spec, flow=flow_inputs(view, orders))
    else:
        materials, zones = discrete_inputs(view)
        planning = PlanningSpec(**spec, time_phased_materials=materials, inter_stage_buffers=zones)
    telemetry, control = observations(view, stale_seconds)
    latest = latest_telemetry(telemetry)
    resources, native_states = {}, {}
    for r in view["resources"]:
        data = selected(Resource6RNode, r)
        data.update(dimension=ResourceDimension(r.get("dimension", "equipment")), state=_state(r.get("state", "unknown")))
        node = Resource6RNode(**data)
        native_states[node.resource_id] = node.state
        resources[node.resource_id] = observed_resource(node, latest.get(node.resource_id), limit)
    return graph_type(view["plant_namespace"], resources=resources, orders=orders, processes=processes,
                      native_resource_states=native_states,
                      schedules=allocations(view), executions=executions(view),
                      telemetry=telemetry, control=control, version_tokens=view["revisions"], planning=planning,
                      synced_at=view["captured_at"], snapshot_id=view["snapshot_id"], consistency=view["consistency"],
                      **_logistics(view), **extension)


def graph_from_cut(view, limit, stale_seconds):
    # An in-place transformation must never change the evidence used by the independent audit.
    normalized = deepcopy(view)
    migrated = False
    for row in normalized["resources"]:
        row["capacity"], row["shift_quota"], legacy = wire_capacity(view, row)
        migrated |= legacy
    graph = replace(_translate(normalized, limit, stale_seconds),
                    legacy_migrations=(FLOW_CAPACITY_MIGRATION,) if migrated else ())
    graph = verify_input_fidelity(view, graph, max_spindle_temp_c=limit)
    if isinstance(graph, TopologyGraph):
        validate_topology(graph)
        from iuos.domain.slot_flow import explicit_flow
        if hybrid_active(graph):
            return replace(graph, unsupported_constraints=hybrid_issues(graph))
        if batch_active(graph):
            return replace(graph, unsupported_constraints=batch_issues(graph))
        if not explicit_flow(graph):
            return replace(graph, unsupported_constraints=topology_rejections(graph))
    return replace(graph, unsupported_constraints=unsupported_constraints(graph))
