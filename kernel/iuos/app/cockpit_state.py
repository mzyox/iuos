"""Read-only operator cockpit projections."""

from iuos.domain import ApprovalStatus
from iuos.engine._prerequisites import retention_alerts
from ._reports import parse_query
from iuos.ring0 import Ring0Error
from .planning_view import diagnostics, snapshot_payload


_RECENT_LIMIT = 20


def _health(runtime):
    adapters = runtime.source.health()
    try:
        chain_valid = runtime.ring0.verify_audit_chain()
    except Ring0Error:
        chain_valid = False
    return {
        "ok": chain_valid and all(health.ready for health in adapters.values()),
        "service": "iuos-kernel", "plant_namespace": runtime.config.plant_namespace,
        "ring0_chain_valid": chain_valid, "adapters": adapters,
    }


def _state(runtime, query=""):
    if query:
        return {"reports": runtime.reports.page(runtime, parse_query(query))}
    tickets = runtime.coordinator.list_tickets()
    graph, cached = runtime.cockpit_snapshot()
    snapshot = snapshot_payload(graph, runtime.latest_plan, verified_plan_id=runtime.verified_plan_id)
    report = diagnostics(graph, runtime.config.max_spindle_temp_c,
                         shortages=snapshot["planning"]["material_shortages"])
    return {
        **snapshot, "snapshot_cached": cached,
        "reports": runtime.reports.page(runtime, {}),
        "retention_alerts": retention_alerts(runtime.coordinator),
        "pending_approvals": [ticket for ticket in tickets if ticket.status == ApprovalStatus.PENDING],
        "recent_approvals": tickets[-_RECENT_LIMIT:],
        "recent_audit": runtime.ring0.list_audit(_RECENT_LIMIT),
        "diagnostics": report,
    }
