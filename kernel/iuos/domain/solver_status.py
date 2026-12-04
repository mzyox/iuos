"""Solver outcomes and the backward-compatible sufficient conflict report."""

from enum import StrEnum


class SolverStatus(StrEnum):
    OPTIMAL = "OPTIMAL"
    FEASIBLE = "FEASIBLE"
    INFEASIBLE = "INFEASIBLE"
    UNKNOWN = "UNKNOWN"
    NOT_RUN = "NOT_RUN"
    MODEL_INVALID = "MODEL_INVALID"


def sufficient_conflict(reasons, method):
    return {"sufficient_conflict_set": reasons, "conflict_set": reasons,
            "proof_level": "sufficient", "method": method}
