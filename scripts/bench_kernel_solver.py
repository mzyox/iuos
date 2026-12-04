"""Run the paired local CP-SAT and Z3 rolling-schedule benchmark on deterministic plant cuts."""

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
from random import Random
import subprocess
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "kernel"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from scripts.bench_kernel_stats import (
    HORIZONS, SEEDS, STRATEGIES, TIERS, calibrated_thresholds, compare_baseline, engineering_targets, summarize,
    validate_pairs, validate_report,
)


@dataclass(frozen=True)
class RunSpec:
    group: str
    operations: int
    seed: int
    mode: str
    use_warm_start: bool
    use_lns: bool
    freeze_horizon_s: int
    budget_s: float
    objective: str = "reschedule_stable"


DEFAULT_BUDGETS = (1.5, 5.0, 28.0)


def experiments(seeds=SEEDS, tiers=TIERS, budgets=DEFAULT_BUDGETS):
    limits = dict(zip(TIERS, budgets, strict=True))
    for n in tiers:
        for seed in seeds:
            for name, (warm, lns) in STRATEGIES.items():
                yield RunSpec("A", n, seed, name, warm, lns, 900, limits[n])
            if n == 300:
                for horizon in HORIZONS:
                    yield RunSpec("B", n, seed, f"freeze_{horizon}", True, False, horizon, limits[n])


def _hardware():
    info = dict(cpu_model=platform.processor(), physical_cores=None, logical_cores=os.cpu_count(), ram_bytes=None)
    if os.name == "nt":
        script = ("$c=Get-CimInstance Win32_Processor; $os=Get-CimInstance Win32_OperatingSystem; "
                  "[pscustomobject]@{cpu_model=($c.Name -join ', '); physical_cores=($c.NumberOfCores|"
                  "Measure-Object -Sum).Sum; logical_cores=($c.NumberOfLogicalProcessors|Measure-Object -Sum).Sum;"
                  " ram_bytes=([int64]$os.TotalVisibleMemorySize*1024); os_caption=$os.Caption} | ConvertTo-Json")
        cmd = ["powershell", "-NoProfile", "-Command", "[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + script]
        info.update(json.loads(subprocess.check_output(cmd).decode("utf-8-sig")))
    elif sys.platform.startswith("linux"):
        roots = Path("/sys/devices/system/cpu").glob("cpu[0-9]*/topology")
        info["physical_cores"] = len({((p/"physical_package_id").read_text(), (p/"core_id").read_text()) for p in roots})
        info["ram_bytes"] = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    return info


def environment(processes):
    import ortools
    import z3
    return dict(os=platform.platform(), os_release=platform.release(), machine=platform.machine(), **_hardware(),
                python=sys.version, python_executable=sys.executable, ortools=ortools.__version__, z3=z3.get_version_string(),
                benchmark_processes=processes, num_search_workers=1)


def _fingerprint(env, specs, budgets):
    digest = sha256()
    paths = [*(ROOT/"kernel"/"iuos").rglob("*.py"), *(ROOT/"scripts").glob("bench_kernel*.py")]
    for path in sorted(paths):
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(path.read_bytes())
    content = [env, budgets, [asdict(s) for s in specs], digest.hexdigest()]
    return sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def _run(spec, graph, baseline, cut_digest, protected):
    from iuos.domain import sha256_hex
    from iuos.engine import plan_schedule, verify_plan
    model_inputs = dict(case_digest=cut_digest, objective=spec.objective, allow_tardiness=True,
                        freeze_horizon_s=spec.freeze_horizon_s, approval_lead_seconds=0)
    before = perf_counter()
    plan = plan_schedule(graph, objective=spec.objective, baseline_plan=baseline, allow_tardiness=True,
                         freeze_horizon_s=spec.freeze_horizon_s, approval_lead_seconds=0, random_seed=spec.seed,
                         use_warm_start=spec.use_warm_start, use_lns=spec.use_lns, max_solve_seconds=spec.budget_s)
    verify_start = perf_counter()
    certificate = verify_plan(plan, graph, baseline_plan=baseline)
    end = perf_counter()
    search, metrics = plan.search_telemetry, plan.stability_metrics
    if search["random_seed"] != spec.seed or search["num_search_workers"] != 1:
        raise ValueError("Solver seed or worker count differs from the controlled experiment")
    certified = plan.feasible and certificate.verified
    return dict(**asdict(spec), case_digest=cut_digest, model_digest=sha256_hex(model_inputs),
                status=plan.status, feasible=plan.feasible, verified=certificate.verified, smt_status=certificate.smt_status,
                optimal_proof=certified and plan.status == "OPTIMAL", timeout=plan.status in ("FEASIBLE", "UNKNOWN"),
                gap_pct=plan.solver_quality.get("optimality_gap_pct") if certified else None,
                model_build_ms=search["model_build_ms"], solve_ms=search["solve_ms"],
                verify_ms=(end-verify_start)*1000, total_ms=(end-before)*1000,
                plan_retention_rate=metrics.get("plan_retention_rate") if certified else None,
                sequence_displacement_l1=metrics.get("sequence_displacement_l1") if certified else None,
                resource_reassignments_count=metrics.get("resource_reassignments_count") if certified else None,
                num_search_workers=search["num_search_workers"], baseline_hints=search["baseline_hints"],
                lns_attempts=search["lns_attempts"], lns_accepts=search["lns_accepts"],
                lns_neighborhoods=[_neighborhood(r) for r in search["lns_neighborhoods"]],
                cp_solve_calls=search["cp_solve_calls"], hint_counts=dict(search["hint_counts"]),
                candidate_operations=len(plan.operations), protected_instances=protected, plan_id=plan.plan_id,
                stages=[dict(r) for r in plan.lexicographic_stages],
                verification_error=str(certificate.violations[:2]) if plan.feasible != certificate.verified else None)


def _neighborhood(raw):
    return dict(before=list(raw["before"]), after=list(raw["after"]), accepted=raw["accepted"],
                free_count=len(raw["free_instances"]), fixed_count=len(raw["fixed_instances"]), status=raw["status"])


def _block(specs):
    from iuos.domain import sha256_hex
    from iuos.domain.plan_identity import plan_digest
    from iuos.engine._freeze_window import freeze_context
    from scripts.bench_kernel_cases import make_case
    first = specs[0]
    graph, baseline, metadata = make_case(first.operations, first.seed)
    meta = dict(metadata, graph_digest=sha256_hex(graph), baseline_digest=plan_digest(baseline))
    case = sha256_hex((meta["graph_digest"], meta["baseline_digest"]))
    protected = {h: len(freeze_context(graph, None, "08:00", "UTC", None, h, baseline, stable=True).anchors)
                 for h in {s.freeze_horizon_s for s in specs}}
    ordered = list(specs)
    Random(first.seed + first.operations).shuffle(ordered)
    return dict(case_digest=case, metadata=meta,
                rows=[_run(s, graph, baseline, case, protected[s.freeze_horizon_s]) for s in ordered])


def _blocks(specs):
    groups = defaultdict(list)
    for s in specs:
        groups[s.operations, s.seed].append(s)
    return sorted(groups.values(), key=lambda block: (block[0].seed, -block[0].operations))


def _checkpoint(path, fingerprint, resume):
    if not resume or not path.exists():
        path.write_text(json.dumps(dict(fingerprint=fingerprint)) + "\n", encoding="utf-8")
        return []
    with path.open(encoding="utf-8") as source:
        if json.loads(source.readline()).get("fingerprint") != fingerprint:
            raise ValueError("Checkpoint inputs, sources or hardware differ; start a fresh measurement")
        return [json.loads(line) for line in source if line.strip()]


def measure(specs, processes, path, fingerprint, resume):
    done = _checkpoint(path, fingerprint, resume)
    seen = {(d["rows"][0]["operations"], d["rows"][0]["seed"]) for d in done}
    blocks = [b for b in _blocks(specs) if (b[0].operations, b[0].seed) not in seen]
    with ProcessPoolExecutor(max_workers=processes) as pool, path.open("a", encoding="utf-8") as stream:
        tasks = {pool.submit(_block, b): (b[0].operations, b[0].seed) for b in blocks}
        try:
            for task in as_completed(tasks):
                block = task.result()
                stream.write(json.dumps(block, separators=(",", ":"), allow_nan=False) + "\n")
                stream.flush()
                done.append(block)
                print(f"Collected {len(done)} seeded cases; {tasks[task]}", flush=True)
        except BaseException:
            for task in tasks:
                task.cancel()
            raise
    return done


def _report(data, env, budgets, fingerprint, pilot, elapsed):
    rows = sorted((r for block in data for r in block["rows"]), key=lambda r: (r["group"], r["operations"], r["seed"], r["mode"]))
    seeds = sorted({r["seed"] for r in rows})
    tiers = sorted({r["operations"] for r in rows})
    aggregate = summarize(rows)
    return dict(schema_version=1, pilot=pilot, measured_at=datetime.now(UTC).isoformat(), elapsed_s=elapsed, environment=env,
                seeds=seeds, configuration=dict(budgets_s=dict(zip(map(str, TIERS), budgets)), source_and_run_fingerprint=fingerprint,
                    objective="reschedule_stable", allow_tardiness=True, quantiles="nearest rank",
                    timing="CP model and solver instrumentation, independent verification; total includes projection overhead.",
                    metrics="Gap and stability distributions use verified incumbents only. n=0 means no evidence.",
                    timeout="Budget-limited outcome: FEASIBLE without a full optimality proof, or UNKNOWN without an incumbent.",
                    freeze_study="B varies protected instances and the optimal prefix for later tiers; hard safety constraints stay fixed.",
                    target_source="Local engineering reference values. Taskbook section 5.3 prescribes the method, with no numeric goals.",
                    model_digest="Content hash of the source cut, explicit baseline and objective/feasibility parameters; search controls excluded."),
                summaries=aggregate, tables={g:[v for v in aggregate if v["group"] == g] for g in ("A", "B")},
                cases={b["case_digest"]: b["metadata"] for b in data}, runs=rows,
                engineering_targets=engineering_targets(), calibrated_ci_thresholds=calibrated_thresholds(aggregate),
                paired_validation=validate_pairs(rows, seeds=seeds, tiers=tiers))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--budgets", type=float, nargs=3, default=DEFAULT_BUDGETS, metavar=("SMALL", "MEDIUM", "LARGE"))
    parser.add_argument("--pilot", action="store_true", help="Measure all three tiers on the first seed only")
    parser.add_argument("--resume", action="store_true", help="Reuse complete seeded blocks only if their fingerprint matches")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--ci-baseline", type=Path, help="Check this run against a previously frozen full report")
    args = parser.parse_args()
    start = perf_counter()
    output = args.output or ROOT/".tmp"/("kernel_bench_pilot.json" if args.pilot else "kernel_bench_report.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    env = environment(args.workers)
    specs = list(experiments(seeds=SEEDS[:1] if args.pilot else SEEDS, budgets=args.budgets))
    fingerprint = _fingerprint(env, specs, args.budgets)
    checkpoint = output.with_suffix(".jsonl")
    data = measure(specs, args.workers, checkpoint, fingerprint, args.resume)
    report = _report(data, env, args.budgets, fingerprint, args.pilot, perf_counter()-start)
    if not args.pilot:
        validate_report(report)
    if args.ci_baseline:
        report["ci_regressions"] = compare_baseline(report, json.loads(args.ci_baseline.read_text(encoding="utf-8")))
    staging = output.with_suffix(".partial.json")
    staging.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    staging.replace(output)
    if report.get("ci_regressions"):
        raise SystemExit(f"Regression threshold exceeded; see {output}")
    print(f"Validated {len(report['runs'])} solves; report {output}", flush=True)


if __name__ == "__main__":
    main()
