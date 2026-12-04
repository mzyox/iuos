"""Recompute paired hybrid results and gates from all observations, including timeouts."""

from collections import Counter, defaultdict
from itertools import product
from math import ceil, isclose, isfinite

from iuos.domain.solver_status import SolverStatus
from scripts.bench_hybrid_cases import MODES, PILOT, SEEDS, SHAPES, TIERS


BUDGET_S = 5
MIN_CERTIFIED = 27
PHASES = ("graph_ms", "model_build_ms", "solve_ms", "planning_ms", "verify_ms", "replay_ms", "total_ms")
MEASURES = ("variables", "constraints", "arcs", "assignment_literals", "peak_working_set_bytes",
            "iterations", "hint_count", "pruned_assignments", "cp_solve_calls")
FEASIBLE = ("OPTIMAL", "FEASIBLE")


def matrix(seeds):
    return product(TIERS, SHAPES, seeds, MODES)


def key(row):
    return tuple(row[k] for k in ("operations", "shape", "seed", "mode"))


def _check(row):
    status, mode = row["status"], row["mode"]
    if status not in {s.value for s in SolverStatus} or mode not in MODES:
        raise ValueError("Unknown mode or status")
    for k in (*PHASES, *MEASURES):
        if type(row[k]) not in (int, float) or not isfinite(row[k]) or row[k] < 0:
            raise ValueError(f"Invalid observation for {k}")
    if (not row["peak_working_set_bytes"] or row["budget_s"] != BUDGET_S or row["workers"] != 1
            or row["feasible"] is not (status in FEASIBLE) or type(row["has_global_bound"]) is not bool
            or any(type(row[k]) is not bool for k in ("verified", "replayed"))):
        raise ValueError("Uncontrolled hybrid run")
    if (row["feasible"] and (type(row["makespan_s"]) is not int or row["makespan_s"] < 0)
            or row["factors"]["width"] * row["factors"]["depth"] != row["operations"]
            or row["process_high_water_bytes"] < row["peak_working_set_bytes"]):
        raise ValueError("Invalid visit count, makespan or process peak")
    if not row["feasible"] and (row["verified"] or row["replayed"] or row["makespan_s"] is not None):
        raise ValueError("A non-solution cannot claim a proof")
    if row["verified"] and (not row["cert_id"] or row["smt_status"] != "UNSAT"):
        raise ValueError("Missing independent proof")
    if row["replayed"] and (row["replay_category"] != "equivalent" or not row["verified"]
                            or row["observed_visits"] != row["operations"]):
        raise ValueError("Partial replay cannot certify a sample")
    if mode == "decomposed" and (status not in ("FEASIBLE", "UNKNOWN", "MODEL_INVALID") or row["has_global_bound"]):
        raise ValueError("A restricted solution cannot claim a global proof")
    bound, gap = row["best_bound"], row["gap_pct"]
    if row["has_global_bound"]:
        value = row["makespan_s"]
        if (mode != "exact" or not row["feasible"] or type(bound) not in (int, float) or not isfinite(bound)
                or type(gap) not in (int, float) or not isfinite(gap)
                or not 0 <= bound <= value or not isclose(100*(value-bound)/max(1, value), gap, abs_tol=1e-6)
                or status == "OPTIMAL" and gap != 0):
            raise ValueError("Inconsistent global bound or gap")
    elif bound is not None or gap is not None or status == "OPTIMAL":
        raise ValueError("Expected a missing bound and gap")


def validate_pairs(rows, expected):
    wanted, seen, pairs = set(expected), set(), {}
    for row in rows:
        _check(row)
        k = key(row)
        if k not in wanted or k in seen:
            raise ValueError(f"Unexpected or duplicate hybrid sample {k}")
        seen.add(k)
        binding = row["case_digest"], row["factors"]
        if not binding[0] or pairs.setdefault(k[:-1], binding) != binding:
            raise ValueError("Unpaired physical input")
    if seen != wanted:
        raise ValueError(f"Missing {len(wanted - seen)} hybrid samples")


def _dist(values):
    xs = sorted(v for v in values if v is not None)
    return dict(n=len(xs), **{name: xs[ceil(len(xs)*p)-1] if xs else None
                               for name, p in (("p50", .5), ("p95", .95), ("max", 1))})


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        n, shape, _, mode = key(row)
        groups[f"{n}-{shape}-{mode}"].append(row)
    cells = {}
    for name, group in sorted(groups.items()):
        proved = [r for r in group if r["verified"] and r["replayed"]]
        states = Counter(r["status"] for r in group)
        cells[name] = dict(samples=len(group), certified=len(proved), certified_rate=len(proved)/len(group),
                           failed_proofs=sum(r["feasible"] for r in group)-len(proved),
                           states={s.value: states[s.value] for s in SolverStatus},
                           global_bounds=sum(r["has_global_bound"] for r in group),
                           observed={k: _dist(r[k] for r in group) for k in (*PHASES, *MEASURES)},
                           certified_metrics={k: _dist(r[k] for r in proved) for k in (*PHASES, "makespan_s", "gap_pct")})
    return cells


def calibrate(rows):
    """Freeze pilot-derived budgets on disjoint seeds before opening the acceptance matrix."""
    validate_pairs(rows, matrix(PILOT))
    gates = {}
    for name, cell in summarize(rows).items():
        if (cell["failed_proofs"] or cell["certified"] < 2
                or any(cell["states"][s] for s in ("MODEL_INVALID", "NOT_RUN", "INFEASIBLE"))):
            raise ValueError(f"Pilot produced insufficient evidence for {name}")
        data = cell["observed"]
        elapsed = data["total_ms"]["p95"]
        gates[name] = dict(min_certified=MIN_CERTIFIED,
                           p95_total_ms=ceil(max(2*elapsed, 1000*BUDGET_S + 1.5*elapsed)),
                           max_working_set_bytes=ceil(1.5*data["peak_working_set_bytes"]["max"]))
    return gates


def evaluate(rows, pilot):
    validate_pairs(rows, matrix(SEEDS))
    gates, cells = calibrate(pilot), summarize(rows)
    failures = []
    for name, cell in cells.items():
        gate = gates[name]
        if cell["certified"] < gate["min_certified"]:
            failures.append([name, "insufficient_certificates"])
        if cell["failed_proofs"] or any(cell["states"][s] for s in ("MODEL_INVALID", "NOT_RUN", "INFEASIBLE")):
            failures.append([name, "invalid_evidence_or_fixture"])
        if cell["observed"]["total_ms"]["p95"] > gate["p95_total_ms"]:
            failures.append([name, "p95_total_ms"])
        if cell["observed"]["peak_working_set_bytes"]["max"] > gate["max_working_set_bytes"]:
            failures.append([name, "max_working_set_bytes"])
    return dict(passed=not failures, failures=failures, cells=cells, gates=gates)
