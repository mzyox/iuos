"""Run K3.4b in its own directory. Pilot first, then run, then summarize if sharded.

python -B scripts/bench_hybrid_solver.py pilot
python -B scripts/bench_hybrid_solver.py run
python -B scripts/bench_hybrid_solver.py summarize

Each invocation uses one process and one solver worker. For parallel drivers use
the same --shards N for all phases, with --shard 0 through N-1 on run only.
"""

import argparse
import ctypes
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import sys
from threading import Event, Thread
from time import perf_counter


ROOT = Path(__file__).resolve().parents[1]
for directory in (ROOT, ROOT / "kernel"):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

from iuos.app.what_if_api import cut_binding, verified_replay
from iuos.domain import canonical_json
from iuos.engine.solver import plan_schedule
from iuos.engine.verifier import verify_plan
from scripts.bench_hybrid_cases import MODES, PILOT, SEEDS, hybrid_case
from scripts.bench_hybrid_stats import BUDGET_S, calibrate, evaluate, key, matrix, summarize, validate_pairs
from tests.fakes.hybrid_fixture import hybrid_graph


class _Counters(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_uint32), ("faults", ctypes.c_uint32), ("peak", ctypes.c_size_t),
                ("current", ctypes.c_size_t), ("other", ctypes.c_size_t * 6)]


def _memory():
    if os.name == "nt":
        values = _Counters()
        values.cb = ctypes.sizeof(values)
        ok = ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(-1), ctypes.byref(values), values.cb)
        if not ok:
            raise ctypes.WinError()
        return values.current, values.peak
    if sys.platform.startswith("linux"):
        fields = {line.split(":")[0]: int(line.split()[1])*1024
                  for line in Path("/proc/self/status").read_text().splitlines() if line.startswith(("VmRSS:", "VmHWM:"))}
        return fields["VmRSS"], fields["VmHWM"]
    raise RuntimeError("Working set measurement requires Windows or Linux")


class _Peak:
    """Per-sample RSS observations plus the OS peak over this process lifetime."""
    def __enter__(self):
        self.peak, self.origin = _memory()
        self.stop = Event()
        self.thread = Thread(target=self._watch, daemon=True)
        self.thread.start()
        return self

    def _watch(self):
        while not self.stop.wait(.01):
            self.peak = max(self.peak, _memory()[0])

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()
        current, self.lifetime = _memory()
        self.peak = max(self.peak, current, self.lifetime if self.lifetime > self.origin else 0)


def _outcome(wire, graph, plan, binding):
    before = perf_counter()
    cert = verify_plan(plan, graph) if plan.feasible else None
    middle = perf_counter()
    replay = verified_replay(wire, plan, cert, binding) if cert is not None else {}
    verified = bool(cert and cert.verified and cert.smt_status == "UNSAT")
    passed = replay.get("passed", False)
    return dict(verified=verified, replayed=passed, cert_id=cert.cert_id if cert else None,
                smt_status=cert.smt_status if cert else None, observed_visits=replay.get("visits"),
                replay_category=replay.get("category"), verify_ms=1000*(middle-before),
                replay_ms=1000*(perf_counter()-middle), proof_failure=None if passed or not cert else
                dict(violations=str(cert.violations[:3]), replay=replay))


def sample(operations, shape, seed, mode):
    with _Peak() as peak:
        started = perf_counter()
        wire, factors = hybrid_case(operations, shape, seed)
        binding = cut_binding(wire)
        graph = hybrid_graph(wire)
        built = perf_counter()
        plan = plan_schedule(graph, as_of=wire["as_of"], max_solve_seconds=BUDGET_S, random_seed=seed,
                             hybrid_mode=mode)
        solved = perf_counter()
        result = _outcome(wire, graph, plan, binding)
        elapsed = perf_counter()-started
    search = plan.search_telemetry
    stats = json.loads(canonical_json(search["hybrid"]))
    if stats.pop("mode") != mode or search["random_seed"] != seed or plan.dispatch_executable:
        raise ValueError("Hybrid mode, seed or dispatch policy drift")
    if plan.feasible and len(plan.operations) != operations:
        raise ValueError("Missing visit in feasible hybrid plan")
    return dict(operations=operations, shape=shape, seed=seed, mode=mode, budget_s=BUDGET_S, factors=factors,
                case_digest=binding["sha256"], workers=search["num_search_workers"], plan_id=plan.plan_id,
                status=str(plan.status), feasible=plan.feasible, makespan_s=plan.makespan_s if plan.feasible else None,
                peak_working_set_bytes=peak.peak, process_high_water_bytes=peak.lifetime,
                graph_ms=1000*(built-started), planning_ms=1000*(solved-built), total_ms=1000*elapsed,
                model_build_ms=search["model_build_ms"], solve_ms=search["solve_ms"],
                cp_solve_calls=search["cp_solve_calls"], **result, **stats)


def _digest(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def identity(shards):
    import ortools
    import z3

    sources = list((ROOT/"scripts").glob("bench_hybrid*.py"))
    for name in ("kernel/iuos", "twin_hub", "southbound_kit", "tests/fakes"):
        sources.extend((ROOT/name).rglob("*.py"))
    code = {p.relative_to(ROOT).as_posix(): sha256(p.read_bytes()).hexdigest() for p in sources}
    return dict(group="K3.4b", code_sha256=_digest(code), budget_s=BUDGET_S, seeds=SEEDS, pilot=PILOT,
                shards=shards, workers=1, os=platform.platform(), cpu=platform.processor(), cpus=os.cpu_count(),
                python=sys.version, ortools=ortools.__version__, z3=z3.get_version_string(),
                count="physical operation instances, excluding phase and transfer records",
                memory="10 ms sampled process working set including fresh OS peaks, plus lifetime process high water",
                timing="elapsed milliseconds from cut generation through independent Z3 and verified replay")


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(f".{os.getpid()}.part")
    temp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False), encoding="utf8")
    temp.replace(path)


def checkpoint(path, run, row):
    _write(path, dict(fingerprint=run, row=row, digest=_digest([run, row])))


def read_sample(path, run):
    blob = json.loads(path.read_text(encoding="utf8"))
    if blob["fingerprint"] != run or blob["digest"] != _digest([run, blob["row"]]):
        raise ValueError(f"Corrupt slice or changed benchmark environment: {path}")
    return blob["row"]


def _slices(folder, run, seeds, execute, shard=0, shards=1, limit=None):
    rows, added = [], 0
    for index, spec in enumerate(matrix(seeds)):
        if index//len(MODES) % shards != shard:
            continue
        path = folder / ("-".join(map(str, spec)) + ".json")
        if not path.exists() and execute:
            if limit is not None and added >= limit:
                return None
            row = sample(*spec)
            validate_pairs([row], [spec])
            checkpoint(path, run, row)
            added += 1
            print(*spec, row["status"], row["verified"], row["replayed"], round(row["total_ms"]), flush=True)
        row = read_sample(path, run)
        if key(row) != spec:
            raise ValueError(f"Unexpected sample in {path}")
        rows.append(row)
    return rows


def drive(args):
    env = identity(args.shards)
    run = _digest(env)
    folder = args.output / run
    print("hybrid", run, folder, flush=True)
    pilot = _slices(folder/"pilot", run, PILOT, args.phase == "pilot", limit=args.limit)
    if pilot is None:
        return
    thresholds = calibrate(pilot)
    epoch = _digest([run, pilot, thresholds])
    frozen = folder/"pilot.json"
    if args.phase == "pilot":
        _write(frozen, dict(fingerprint=run, environment=env, epoch=epoch, gates=thresholds, rows=pilot,
                            cells=summarize(pilot)))
        print("projected single-worker seconds", round(sum(r["total_ms"] for r in pilot)*len(SEEDS)/len(PILOT)/1000))
        return
    if json.loads(frozen.read_text(encoding="utf8"))["epoch"] != epoch:
        raise ValueError("Pilot changed after calibration")
    if args.phase == "run":
        part = _slices(folder/"samples", epoch, SEEDS, True, args.shard, args.shards, args.limit)
        if args.shards > 1 or part is None:
            return
    rows = _slices(folder/"samples", epoch, SEEDS, False)
    result = evaluate(rows, pilot)
    _write(folder/"report.json", dict(fingerprint=run, epoch=epoch, environment=env, rows=rows, **result))
    print("hybrid gate", result["passed"], result["failures"])
    if not result["passed"]:
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("pilot", "run", "summarize"))
    parser.add_argument("--output", type=Path, default=ROOT/".tmp"/"hybrid_bench")
    parser.add_argument("--shards", type=int, default=1)
    parser.add_argument("--shard", type=int, default=0)
    parser.add_argument("--limit", type=int, help="Maximum new slices this invocation. Does not reduce acceptance scope.")
    args = parser.parse_args()
    if not 0 <= args.shard < args.shards or args.limit is not None and args.limit < 1:
        parser.error("Invalid shard or limit")
    drive(args)


if __name__ == "__main__":
    main()
