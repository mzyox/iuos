"""Content addresses for the schedule and the claims bound to its certificate."""

from dataclasses import fields
from typing import Mapping

from .canonical import sha256_hex


_SEARCH_FIELDS = frozenset({
    "created_at", "solver", "solver_seconds", "wall_time", "wall_time_ms", "wall_time_s",
    "num_workers", "workers", "worker_count", "num_search_workers", "solver_quality", "search_telemetry",
    "objective_bound", "best_bound", "gap_pct", "optimality_gap_pct",
})


def _schedule_fields(record):
    # Strip instrumentation only at the solver-result boundary. Plant identifiers
    # such as a resource called "workers" remain ordinary signed business data.
    payload = {key: value for key, value in record.items() if key not in _SEARCH_FIELDS}
    if isinstance(payload.get("lexicographic_stages"), (list, tuple)):
        payload["lexicographic_stages"] = [
            {key: row[key] for key in ("stage_name", "status", "objective_value") if key in row}
            if isinstance(row, Mapping) else row
            for row in payload["lexicographic_stages"]
        ]
    return payload


def _plan_payload(plan):
    record = _schedule_fields({field.name: getattr(plan, field.name) for field in fields(plan)})
    record["flow_result"] = _schedule_fields(plan.flow_result)
    record["critical_thresholds"] = [{k: v for k, v in row.items() if k not in ("probes", "time_budget_s")}
                                     for row in plan.critical_thresholds]
    return record


def candidate_id(plan):
    payload = _plan_payload(plan)
    del payload["plan_id"]
    prefix = "plan-frozen-" if plan.freeze_horizon_s or plan.baseline_plan_id is not None else "plan-"
    return prefix + sha256_hex(payload)


def plan_digest(plan):
    return sha256_hex(_plan_payload(plan))
