"""Combine bounds across mutually exclusive unit admissions or component assignments."""

from dataclasses import replace

from ._stable_search import STAGES, stage_row


class BranchBounds:
    def __init__(self):
        self.branches = []

    def record(self, status, ledger):
        if status != "INFEASIBLE":
            self.branches.append(ledger)

    def merge(self, vector, local, exhausted):
        # Every objective has a mathematical lower bound of zero in an unexplored branch.
        if exhausted and len(self.branches) == 1:
            status = "OPTIMAL" if all(row["status"] == "OPTIMAL" for row in local) else "FEASIBLE"
            return status, tuple(local)
        active = [*self.branches] if exhausted else [*self.branches, ()]
        result = [stage_row(name) for name in STAGES]
        complete = True
        for index, name in enumerate(STAGES):
            if local[index]["status"] == "NOT_RUN":
                break
            value = vector[index]
            bounds, remaining = [], []
            for branch in active:
                row = branch[index] if branch else {}
                bound = row.get("best_bound") or 0
                bounds.append(bound)
                if bound <= value:
                    # Later local bounds assume this branch's proven optimal prefix.
                    certified = row.get("status") == "OPTIMAL" and row["objective_value"] == value
                    remaining.append(branch if certified else ())
            lower = min(bounds)
            proved = lower == value and local[index]["status"] == "OPTIMAL"
            result[index] = stage_row(name, "OPTIMAL" if proved else "FEASIBLE", value, lower)
            complete &= proved
            active = remaining
        return "OPTIMAL" if complete and result[-1]["status"] == "OPTIMAL" else "FEASIBLE", tuple(result)

    def candidate(self, plan, exhausted):
        values = plan.solver_quality["incumbent_objectives"]
        status, stages = self.merge(values, plan.lexicographic_stages, exhausted)
        return replace(plan, status=status, lexicographic_stages=stages)
