"""Paired-design validation and empirical statistics for the rolling-schedule benchmark."""

from collections import Counter, defaultdict
from math import ceil, isfinite


SEEDS = tuple(range(101, 131))
TIERS = (100, 300, 1000)
STRATEGIES = {"cold_start": (False, False), "warm_start": (True, False), "warm_start_lns": (True, True)}
HORIZONS = (0, 900, 1800)
PHASES = ("model_build_ms", "solve_ms", "verify_ms", "total_ms")
MEASURES = ("gap_pct", "plan_retention_rate", "sequence_displacement_l1", "resource_reassignments_count")


def distribution(values):
    data = sorted(v for v in values if v is not None)
    if any(not isfinite(v) for v in data):
        raise ValueError("Nonfinite benchmark value")
    if not data:
        return dict(n=0, p50=None, p95=None, max=None)
    return dict(n=len(data), p50=data[ceil(len(data)*0.50)-1], p95=data[ceil(len(data)*0.95)-1], max=data[-1])


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["group"], row["operations"], row["mode"]].append(row)
    summary = []
    for (group, size, mode), runs in sorted(groups.items()):
        n = len(runs)
        usable = [r for r in runs if r["feasible"] and r["verified"]]
        def rate(field):
            return sum(r[field] for r in runs) / n
        metrics = {k: distribution(r[k] for r in usable) for k in MEASURES}
        timing = {k: distribution(r[k] for r in runs) for k in PHASES}
        summary.append(dict(group=group, operations=size, mode=mode, n=n, verified_incumbents=len(usable),
                            feasible_rate=rate("feasible"), verified_incumbent_rate=len(usable)/n,
                            optimal_proof_rate=rate("optimal_proof"), timeout_rate=rate("timeout"),
                            statuses=dict(Counter(r["status"] for r in runs)), timings_ms=timing, metrics=metrics))
    return summary


def _check_mode(row):
    group, mode = row["group"], row["mode"]
    if group == "A" and mode in STRATEGIES:
        warm, lns = STRATEGIES[mode]
        horizon = 900
    elif group == "B" and mode in {f"freeze_{h}" for h in HORIZONS} and row["operations"] == 300:
        warm, lns, horizon = True, False, int(mode.split("_")[1])
    else:
        raise ValueError(f"Unexpected benchmark arm {group}/{mode}")
    if (warm, lns, horizon) != (row["use_warm_start"], row["use_lns"], row["freeze_horizon_s"]):
        raise ValueError(f"Changed ablation controls for {group}/{mode}")


def validate_pairs(rows, *, seeds=SEEDS, tiers=TIERS):
    wanted = {(g, n, s) for n in tiers for s in seeds for g in (("A", "B") if n == 300 else ("A",))}
    pairs = defaultdict(list)
    by_case = defaultdict(set)
    for row in rows:
        key = row["group"], row["operations"], row["seed"]
        if key not in wanted:
            raise ValueError(f"Unexpected seeded case {key}")
        _check_mode(row)
        pairs[key].append(row)
        by_case[key[1:]].add(row["case_digest"])
    if set(pairs) != wanted or any(len(v) != 1 for v in by_case.values()):
        raise ValueError("Missing or unpaired benchmark cases")
    for (group, _, _), block in pairs.items():
        if len(block) != 3 or len({r["mode"] for r in block}) != 3:
            raise ValueError("Duplicated or incomplete three-arm comparison")
        for field in ("case_digest", "budget_s", "objective", "num_search_workers"):
            if len({r[field] for r in block}) != 1:
                raise ValueError(f"Paired controls differ on {field}")
        math_models = {r["model_digest"] for r in block}
        if len(math_models) != (1 if group == "A" else 3):
            raise ValueError("Unexpected mathematical model changes between arms")
    return dict(valid=True, matched_triplets=len(pairs), unique_seeded_cases=len(by_case), runs=len(rows))


def engineering_targets():
    # These engineering targets are aspirational and recorded separately from observations.
    return {str(n): dict(total_p95_ms=ms, verified_incumbent_rate=0.95)
            for n, ms in ((100, 3000), (300, 6000), (1000, 15000))}


def calibrated_thresholds(summaries):
    limits = []
    for row in summaries:
        time_limits = {k: ceil(v["p95"] * 1.35 + 10) for k, v in row["timings_ms"].items()}
        # Allow the loss of at most one additional certified result in a paired 30-seed run.
        minimum = max(0, row["verified_incumbents"] - 1)
        limits.append(dict(group=row["group"], operations=row["operations"], mode=row["mode"],
                           phase_p95_ceiling_ms=time_limits, min_verified_incumbents=minimum,
                           observations=row["n"], zero_incumbents=row["verified_incumbents"] == 0))
    return dict(method="Observed nearest-rank P95 x 1.35 + 10 ms per phase; at most one fewer verified incumbent.",
                applicability="Matching measurement environment, budgets and case hashes. Provisional single-cohort calibration.",
                arms=limits)


def compare_baseline(report, baseline):
    if (report["environment"] != baseline["environment"] or report["seeds"] != baseline["seeds"] or
            report["configuration"]["budgets_s"] != baseline["configuration"]["budgets_s"] or
            set(report["cases"]) != set(baseline["cases"])):
        raise ValueError("CI comparison requires matching hardware, software, budgets and seeded inputs")
    actual = {(r["group"], r["operations"], r["mode"]): r for r in report["summaries"]}
    failures = []
    for limit in baseline["calibrated_ci_thresholds"]["arms"]:
        key = limit["group"], limit["operations"], limit["mode"]
        row = actual[key]
        if row["verified_incumbents"] < limit["min_verified_incumbents"]:
            failures.append(dict(arm=key, metric="verified_incumbents", observed=row["verified_incumbents"],
                                 threshold=limit["min_verified_incumbents"]))
        for field, ceiling in limit["phase_p95_ceiling_ms"].items():
            if (value := row["timings_ms"][field]["p95"]) > ceiling:
                failures.append(dict(arm=key, metric=field, observed=value, threshold=ceiling))
    return failures


def validate_report(report):
    rows = report["runs"]
    check = validate_pairs(rows)
    if report["seeds"] != list(SEEDS) or report["environment"]["num_search_workers"] != 1:
        raise ValueError("Wrong seed schedule or CP worker count")
    for row in rows:
        if any(row[k] < 0 or not isfinite(row[k]) for k in PHASES):
            raise ValueError("Invalid timing observation")
        if row["feasible"] != row["verified"]:
            raise ValueError(f"Solver and independent verifier disagree for {row['seed']}/{row['mode']}")
        if row["optimal_proof"] and (row["status"] != "OPTIMAL" or not row["verified"]):
            raise ValueError("Unverified proof counted")
    if summarize(rows) != report["summaries"] or check != report["paired_validation"]:
        raise ValueError("Reported aggregate disagrees with raw observations")
    return check
