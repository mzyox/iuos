"""Bounded, one-variable feasibility probes."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from time import monotonic

from ._schedule_time import effective_due_seconds


def wait_thresholds(plan):
    """Necessary wait limits from contradictory transfer bounds in the sufficient core."""
    if plan.status != "INFEASIBLE":
        return ()
    core = plan.infeasibility_explanation.get("sufficient_conflict_set", ())
    return tuple({**row, "status": "necessary", "minimum_required_max_wait_s": row["min_lag_s"]}
                 for row in core if row["constraint"] == "max_wait_s" and row["min_lag_s"] > row["max_wait_s"])


def _change_due(graph, key, seconds):
    orders = dict(graph.orders)
    orders[key] = replace(orders[key], due_s=seconds, due_at="", due_minutes=0)
    spec = graph.planning
    if flow := spec.flow:
        rows = tuple({**r, "due_s": seconds} if r["id"] == key else r for r in flow.orders)
        spec = replace(spec, flow=replace(flow, orders=rows))
    return replace(graph, orders=orders, planning=spec)


def search_thresholds(graph, plan, solve, limit):
    if plan.status != "INFEASIBLE" or not plan.shift_started_at:
        return ()
    budget = min(limit, 20.0)
    deadline = monotonic() + budget
    origin = datetime.fromisoformat(plan.shift_started_at).astimezone(UTC)
    results = []
    for key in plan.order_ids:
        due = effective_due_seconds(graph.orders[key], origin, plan.plant_timezone)
        if due is None or due >= plan.horizon_s or monotonic() >= deadline:
            continue
        low, high = due, plan.horizon_s
        probes = 0
        confirmed = False
        while monotonic() < deadline:
            mid = (low + high) // 2 if confirmed else high
            trial = solve(_change_due(graph, key, mid), probe=True, timeout=max(.001, deadline - monotonic()))
            probes += 1
            if trial.feasible:
                confirmed, high = True, mid
            elif trial.status == "INFEASIBLE":
                low = mid
            else:
                break
            if high - low <= 1:
                break
        info = dict(order_id=key, probes=probes, time_budget_s=budget, original_due_s=due,
                    fixed_inputs="Only this order's deadline varies. All other inputs and the horizon are fixed.")
        if confirmed and high - low == 1:
            info.update(status="exact", earliest_feasible_due_s=high,
                        earliest_feasible_due_at=(origin + timedelta(seconds=high)).isoformat())
        else:
            info.update(status="unreachable" if low == plan.horizon_s else "inconclusive")
        results.append(info)
    return tuple(results)
