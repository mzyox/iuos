"""Public parameters, stage dispositions, and reporting for stable rescheduling."""

from ._stability_metrics import concrete_metrics


STAGES = ("frozen_violations", "weighted_tardiness", "plan_perturbation", "efficiency")


def validate_preferences(weights, tolerance):
    for name, value in zip(("alpha", "beta", "gamma", "retention_tolerance_s"), (*weights, tolerance), strict=True):
        if type(value) is not int or value < 0:
            raise ValueError(f"{name} must be a nonnegative integer")
        if name != "retention_tolerance_s" and value > 2**63-1:
            raise ValueError(f"{name} exceeds the signed 64-bit CP-SAT coefficient range")


def _terminal_stages(plan, frozen):
    values = (frozen, 0, 0, 0)
    if plan.feasible and (plan.status != "OPTIMAL" or plan.operations):
        raise ValueError("A scheduled incumbent requires a stage ledger")
    return tuple(dict(stage_name=name, status="OPTIMAL" if plan.feasible else plan.status if i == 0 else "NOT_RUN",
                      objective_value=value if plan.feasible else None, best_bound=value if plan.feasible else None,
                      gap_pct=0.0 if plan.feasible else None) for i, (name, value) in enumerate(zip(STAGES, values)))


def optimality_gap(ledger):
    for row in ledger:
        if row["status"] != "OPTIMAL":
            return row["gap_pct"]
    return 0.0


def stability_fields(ctx, plan, graph, tolerance):
    metrics = {} if ctx.comparison_error else concrete_metrics(ctx, plan, graph, tolerance)
    if plan.objective != "reschedule_stable":
        quality = dict(optimality_gap_pct=0.0 if plan.status == "OPTIMAL" else None)
        if ctx.comparison_error:
            quality["comparison_unavailable"] = ctx.comparison_error
        return dict(stability_metrics=metrics, retention_tolerance_s=tolerance, solver_quality=quality)
    ledger = plan.lexicographic_stages or _terminal_stages(plan, metrics["frozen_violations_count"])
    return dict(stability_metrics=metrics, perturbation_weights=ctx.weights, retention_tolerance_s=tolerance,
                stability_scope_all=ctx.scope_all, lexicographic_stages=ledger,
                solver_quality=dict(optimality_gap_pct=optimality_gap(ledger), bound_source="solver_reported"))
