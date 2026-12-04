"""K4.3 derives an independent expected trace from a certified, immutable schedule."""
from dataclasses import replace
import json

from iuos.adapters.southbound_client import validate_wire
from iuos.adapters.southbound_graph import graph_from_cut
from iuos.domain import canonical_json
from iuos.domain.assembly_rebinding import project_bindings
from iuos.domain.plan_identity import plan_digest
from iuos.engine.verifier import verify_plan


def recheck(wire, plan, cert, baseline_plan, temperature_limit, stale_seconds):
    validate_wire(wire["protocol_version"], "snapshot", wire)
    if (plan.plant_namespace != wire["plant_namespace"] or plan.snapshot_id != wire["snapshot_id"]
            or plan.version_tokens != wire["revisions"] or plan.consistency != wire["consistency"]
            or (plan.as_of or wire["plant"]["shift_start"]) != wire["as_of"]):
        raise ValueError("Plan must be anchored at this exact frozen cut")
    if not cert.verified or cert.plan_id != plan.plan_id or cert.plan_digest != plan_digest(plan):
        raise ValueError("A feasible, independently certified schedule is required")
    if plan.ad_hoc_unavailable_windows or plan.disabled_resources:
        raise ValueError("Project scenario changes onto a separate source cut first")
    graph = graph_from_cut(wire, temperature_limit, stale_seconds)
    proof = verify_plan(plan, graph, baseline_plan=baseline_plan, max_spindle_temp_c=temperature_limit)
    if not proof.verified or replace(proof, verified_at=cert.verified_at) != cert:
        raise ValueError("Certificate differs from independent frozen graph verification")


def reference(wire, plan):
    if plan.assembly_rebindings:
        wire["units"], wire["assemblies"] = project_bindings(wire["units"], wire["assemblies"],
                                                              plan.assembly_rebindings)
    model = wire["plant"]["planning_model"]
    claims = json.loads(canonical_json(plan.material_lot_allocations))
    if model == "flow_sequence":
        from ._flow_reference import flow_reference
        rows = flow_reference(wire, plan)
    elif model == "discrete_job_shop":
        from ._job_reference import job_reference, job_claims
        rows = job_reference(wire, plan)
        claims = job_claims(wire, plan)
    elif model == "hybrid_plant":
        from ._hybrid_reference import hybrid_reference
        rows = hybrid_reference(wire, plan)
    else:
        raise ValueError("No independent projection for this topology")
    scope = list(plan.order_ids) or sorted({op.order_id for op in plan.operations})
    return dict(rows, selected_order_ids=scope, material_lot_allocations=claims)
