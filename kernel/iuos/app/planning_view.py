"""Shared HTTP and MCP projections of a versioned planning snapshot."""

from dataclasses import fields

from iuos.domain.fidelity import fidelity_fields
from iuos.engine import diagnose_graph
from iuos.engine.solver import diagnose_material_shortages


_DOMAINS = {
    "erp": ("orders",), "capp": ("processes",), "aps": ("resources", "schedules"),
    "mes": ("executions",), "scada": ("telemetry",), "plc": ("control",),
}
_TABLES = {field for group in _DOMAINS.values() for field in group}


def _snapshot_fields(domains):
    if domains is None:
        return _TABLES
    selected = set()
    for domain in domains:
        name = domain.lower()
        if name in _DOMAINS:
            selected.update(_DOMAINS[name])
        elif name in _TABLES:
            selected.add(name)
        elif name != "planning":
            raise ValueError(f"Unknown snapshot domain: {domain}")
    return selected


def _candidate(plan, orders, resources, verified_plan_id):
    if plan is None:
        return None
    schedules = {}
    for op in plan.operations:
        if op.order_id in orders and resources.intersection(op.resource_ids):
            order = op.order_id.replace("%", "%25").replace("/", "%2F")
            key = f"{order}/{op.operation_instance_id}"
            schedules[key] = {"allocation_id": key, **{f.name: getattr(op, f.name) for f in fields(op)}}
    return {"plan_id": plan.plan_id, "verified": plan.plan_id == verified_plan_id, "status": plan.status, "as_of": plan.as_of, "schedules": schedules,
            "snapshot_id": plan.snapshot_id, "consistency": plan.consistency,
            **fidelity_fields(plan), "dispatch_executable": plan.dispatch_executable,
            "pending_external_actions": plan.pending_external_actions,
            "assembly_rebindings": plan.assembly_rebindings,
            "freeze_horizon_s": plan.freeze_horizon_s, "has_baseline": plan.has_baseline,
            "baseline_plan_id": plan.baseline_plan_id, "frozen_violations_count": plan.frozen_violations_count,
            "lexicographic_stages": plan.lexicographic_stages, "stability_metrics": plan.stability_metrics,
            "solver_quality": plan.solver_quality,
            "frozen_violation_details": tuple(row for row in plan.frozen_violation_details if row["order_id"] in orders),
            "material_lot_allocations": tuple(r for r in plan.material_lot_allocations if r["order_id"] in orders),
            "strategy_id": plan.strategy_id, "covered_constraints": plan.covered_constraints,
            "makespan_s": plan.makespan_s, "total_cost": plan.total_cost, "allow_tardiness": plan.allow_tardiness,
            "tardiness_s": plan.tardiness_s, "total_tardiness_s": plan.total_tardiness_s,
            "ad_hoc_unavailable_windows": plan.ad_hoc_unavailable_windows}


def _planning(graph, plan, orders, resources, verified_plan_id):
    spec = graph.planning
    metadata = {"shift_started_at": spec.shift_started_at, "timezone": spec.plant_timezone,
                "horizon_s": spec.horizon_s, "opening_buffers": {b.buffer_id: b.initial_occupancy
                                                               for b in spec.inter_stage_buffers},
                "lines": {}, "units": [], "unit_count": 0}
    if spec.shift_started_at:
        metadata.update(date=spec.shift_started_at[:10], shift_start=spec.shift_started_at[11:19])
    if spec.time_phased_materials.requirements or spec.time_phased_materials.supplies:
        metadata["materials"] = spec.time_phased_materials
    if spec.flow is not None:
        metadata.update(spec.flow.summary())
    metadata["units"] = [row for row in metadata["units"] if row["order"] in orders]
    metadata["lines"] = {key: row for key, row in metadata["lines"].items() if key in resources}
    metadata["material_shortages"] = diagnose_material_shortages(graph)
    if plan is not None and plan.version_tokens != graph.version_tokens:
        plan = None
    metadata["candidate_plan"] = _candidate(plan, orders, resources, verified_plan_id)
    return metadata


def snapshot_payload(graph, plan=None, domains=None, order_ids=None, resource_ids=None, *, verified_plan_id=""):
    orders = set(graph.orders) if order_ids is None else set(order_ids).intersection(graph.orders)
    resources = set(graph.resources) if resource_ids is None else set(resource_ids).intersection(graph.resources)
    tables = {
        "orders": {key: {f.name: getattr(row, f.name) for f in fields(row)}
                   for key, row in graph.orders.items() if key in orders},
        "resources": {key: row for key, row in graph.resources.items() if key in resources},
        "schedules": {key: row for key, row in graph.schedules.items()
                      if row.order_id in orders and resources.intersection(row.resource_ids)},
        "executions": {key: row for key, row in graph.executions.items()
                       if row.order_id in orders and (resource_ids is None or row.resource_id in resources)},
        "telemetry": graph.telemetry, "control": graph.control, "processes": graph.processes,
    }
    return {"plant_namespace": graph.plant_namespace, "synced_at": graph.synced_at,
            "snapshot_id": graph.capture_id, "consistency": graph.consistency,
            **fidelity_fields(graph),
            "planning": _planning(graph, plan, orders, resources, verified_plan_id),
            **{key: tables[key] for key in sorted(_snapshot_fields(domains))}}


def diagnostics(graph, max_spindle_temp_c, order_ids=None, shortages=None):
    report = diagnose_graph(graph, max_spindle_temp_c)
    report["unsupported_constraints"] = graph.unsupported_constraints
    if order_ids is not None:
        for name in ("allocation_faults", "process_version_drift", "capability_gaps"):
            report[name] = [row for row in report[name] if row["order_id"] in order_ids]
    report["material_shortages"] = diagnose_material_shortages(graph) if shortages is None else shortages
    return report
