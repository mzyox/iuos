"""Recount concrete dispatch changes against the baseline without consulting the CP model."""

from iuos.domain.instances import instance_key
from iuos.domain.plan_identity import candidate_id
from ._execution_windows import shift_second
from ._freeze_evidence import violation_detail
from ._freeze_window import replay_context


class FreezeViolation(ValueError):
    pass


def check_freeze(z3, plan, graph, baseline_plan=None):
    if type(plan.frozen_violations_count) is not int or type(plan.has_baseline) is not bool:
        raise FreezeViolation("Invalid freeze declaration")
    identified = plan.plan_id.startswith("plan-frozen-")
    if (not identified and type(plan.freeze_horizon_s) is int and plan.freeze_horizon_s == 0 and baseline_plan is None
            and plan.baseline_plan_id is None and not plan.baseline_operations
            and not plan.frozen_violation_details and plan.frozen_violations_count == 0):
        return
    try:
        ctx = replay_context(plan, graph, baseline_plan)
        actual = {instance_key(op): op for op in plan.operations}
        expected_details, terms = [], []
        for key, anchor in sorted(ctx.anchors.items()):
            op = actual.get(key)
            changed = z3.BoolVal(True) if op is None else z3.Or(
                z3.IntVal(shift_second(op.starts_at, ctx.origin)) != anchor.start_s,
                sorted(op.resource_ids) != list(anchor.resource_ids))
            terms.append(z3.If(changed, 1, 0))
            if z3.is_true(z3.simplify(changed)):
                expected_details.append(violation_detail(key, anchor, op, actual, graph, ctx, plan))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
        raise FreezeViolation(str(exc)) from exc
    proof = z3.Solver()
    proof.add(z3.Sum(terms) != plan.frozen_violations_count)
    if proof.check() != z3.unsat:
        raise FreezeViolation(f"frozen_violations_count is {plan.frozen_violations_count}, expected {len(expected_details)}")
    if plan.has_baseline != ctx.has_baseline or tuple(expected_details) != plan.frozen_violation_details:
        raise FreezeViolation("Frozen operation evidence differs from the baseline and dispatch operations")
    if (identified or plan.freeze_horizon_s or plan.baseline_plan_id is not None) and plan.plan_id != candidate_id(plan):
        raise FreezeViolation("Freeze request or candidate changed under its retained plan_id")
