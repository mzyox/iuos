"""Per-request CP search controls and timings. Hints never change the base constraints."""

from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import perf_counter


SEARCH_SEED = ContextVar("iuos_cp_seed", default=None)


@dataclass
class SearchOptions:
    baseline: dict
    use_warm_start: bool
    use_lns: bool
    random_seed: int = 42
    lns_neighborhood_size: int = 12
    hints: Counter = field(default_factory=Counter, init=False)
    neighborhoods: list = field(default_factory=list, init=False)
    build_s: float = field(default=0.0, init=False)
    solve_s: float = field(default=0.0, init=False)
    workers: int = field(default=1, init=False)
    calls: int = field(default=0, init=False)

    def report(self):
        return dict(model_build_ms=1000*self.build_s, solve_ms=1000*self.solve_s,
                    use_warm_start=self.use_warm_start, use_lns=self.use_lns, baseline_hints=sum(self.hints.values()),
                    hint_counts={k: self.hints[k] for k in ("start", "resource", "sequence")},
                    lns_attempts=len(self.neighborhoods), lns_accepts=sum(r["accepted"] for r in self.neighborhoods),
                    lns_neighborhoods=tuple(self.neighborhoods), num_search_workers=self.workers,
                    random_seed=self.random_seed, cp_solve_calls=self.calls)

    def run(self, run, cp, model, seconds):
        token = SEARCH_SEED.set(self.random_seed)
        started = perf_counter()
        try:
            return run(cp, model, seconds)
        finally:
            self.solve_s += perf_counter() - started
            self.calls += 1
            SEARCH_SEED.reset(token)


class SearchFrame:
    def __init__(self, options, model, assignments, valid=None):
        self.options, self.model, self.assignments = options, model, assignments
        self.hinted, self.valid = set(), set()
        if options.use_warm_start:
            self._warm(valid or (lambda *_: True))

    def hint(self, var, value, kind):
        if isinstance(var, int) or var.index in self.hinted:
            return
        domain = tuple(var.proto.domain)
        if not any(lo <= value <= hi for lo, hi in zip(domain[::2], domain[1::2])):
            return
        self.model.add_hint(var, value)
        self.hinted.add(var.index)
        self.options.hints[kind] += 1

    def _warm(self, valid):
        for key in sorted(self.options.baseline.keys() & self.assignments.keys()):
            anchor = self.options.baseline[key]
            start, choices = self.assignments[key]
            resources = set(anchor.resource_ids)
            if resources - choices.keys() or not valid(key, anchor):
                continue
            if any(isinstance(v, int) and v != int(rid in resources) for rid, v in choices.items()):
                continue
            if isinstance(start, int) and start != anchor.start_s:
                continue
            if not isinstance(start, int):
                domain = tuple(start.proto.domain)
                if not any(a <= anchor.start_s <= b for a, b in zip(domain[::2], domain[1::2])):
                    continue
            self.valid.add(key)
            self.hint(start, anchor.start_s, "start")
            for rid, value in choices.items():
                self.hint(value, int(rid in resources), "resource")

    @property
    def refine(self):
        return self.options.use_lns and len(self.assignments) >= 2


def search_pass(run, cp, model, remaining, goals, frame, *, first):
    """Spend the shared wall budget on unrestricted search, then optional incumbent refinement."""
    started = perf_counter()
    local = frame is not None and frame.refine and first and bool(goals) and remaining > 0
    # Restarting UNKNOWN discards presolve and branch progress. Keep one continuous
    # search, leaving a small tail for local improvement if we get a witness.
    allowance = remaining * 0.95 if local else remaining
    solver, status = frame.options.run(run, cp, model, allowance) if frame else run(cp, model, allowance)
    bound, seconds = solver.best_objective_bound, solver.wall_time
    if local and status in (cp.OPTIMAL, cp.FEASIBLE):
        from ._lns_search import refine
        left = max(0.0, remaining - (perf_counter()-started))
        solver = refine(cp, model, frame, goals, solver, status == cp.OPTIMAL, left * 0.30)
    return solver, status, bound, seconds


def keep_incumbent(cp, incumbent, trial, status, goals, current):
    """Keep a lexicographically stronger known witness on a later time-limited pass."""
    if incumbent is None or status not in (cp.OPTIMAL, cp.FEASIBLE):
        return trial, status
    if tuple(incumbent.value(g) for g in goals) >= tuple(trial.value(g) for g in goals):
        return trial, status
    # A later conditional optimum can trade away an earlier, merely feasible objective.
    if incumbent.value(current) != trial.value(current):
        status = cp.FEASIBLE
    return incumbent, status
