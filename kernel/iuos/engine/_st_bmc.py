"""Bounded refutation on the parsed final source, with concrete replay of every SAT result."""

from collections import defaultdict
from hashlib import sha256
from time import monotonic

from iuos.domain import sha256_hex
from ._st_properties import concrete, violations
from ._st_scan import initial, parse, scan
from .st_machine import FLAGS, MAX_BOUND, minimum_bound, validate_spec


def _inputs(z3, solver, index):
    values = {n: z3.Bool(f"s{index}_{n}") for n in FLAGS}
    temp, age = z3.Ints(f"s{index}_temp s{index}_age")
    solver.add(temp >= -32768, temp <= 32767, age >= 0, age <= 65535)
    return dict(values, TempDeciC=temp, AgeMs=age)


def _check(z3, solver, deadline, goal):
    remaining = int((deadline-monotonic())*1000)
    if remaining <= 0:
        return "UNKNOWN", None
    solver.set(timeout=remaining)
    solver.push()
    try:
        solver.add(goal)
        result = solver.check()
        return str(result).upper(), solver.model() if result == z3.sat else None
    finally:
        solver.pop()


def _witness(z3, model, observations, program, spec, standby, name):
    rows = []
    for row in observations:
        evaluated = {n: model.eval(v, model_completion=True) for n, v in row.items()}
        rows.append({n: z3.is_true(v) if n in FLAGS else v.as_long() for n, v in evaluated.items()})
    trace = concrete(program, spec, standby, rows)
    for i, entry in enumerate(trace):
        if name in entry["violations"]:
            return trace[:i+1]
    raise ValueError("SAT model does not reproduce on the concrete scan interpreter")


def _prove(z3, program, spec, standby, deadline, report):
    solver = z3.Solver()
    observations, phases, failures = [], [], defaultdict(list)
    prior = initial()
    for k in range(report["bound_k"]):
        inputs = _inputs(z3, solver, k)
        observations.append(inputs)
        state = scan(program, prior, inputs, z3)
        phases.append(state["Phase"])
        for name, bad in violations(z3, spec, standby, prior, inputs, state).items():
            failures[name].append(bad)
        prior = state
    report["assumptions_status"], _ = _check(z3, solver, deadline, True)
    if report["assumptions_status"] != "SAT":
        return "UNKNOWN" if report["assumptions_status"] == "UNKNOWN" else "INCONSISTENT"
    targets = [0] if standby else [0, 1, 2, 3]
    reachable = z3.And(*(z3.Or(*(p == n for p in phases)) for n in targets))
    report["reachability"], _ = _check(z3, solver, deadline, reachable)
    if report["reachability"] != "SAT":
        return "UNKNOWN" if report["reachability"] == "UNKNOWN" else "UNREACHABLE"
    for name, predicates in failures.items():
        status, model = _check(z3, solver, deadline, z3.Or(*predicates))
        report["properties"][name] = status
        if status == "SAT":
            trace = _witness(z3, model, observations, program, spec, standby, name)
            report["counterexamples"][name] = trace
            if not report["trace"]:
                report["trace"] = trace
    results = set(report["properties"].values())
    return "SAT" if "SAT" in results else "UNSAT" if results == {"UNSAT"} else "UNKNOWN"


def prove(z3, source, spec, standby, bound_k, timeout_ms):
    report = dict(verified=False, status="UNSUPPORTED", proof_version="iuos.st.bmc.v1", bound_k=bound_k,
                  standby=standby, properties={}, counterexamples={}, trace=[],
                  assumptions=["Cold start IDLE, commands off, ET zero, Previous TRUE. Power loss restarts cold.",
                               "All Boolean combinations and INT temperature in tenths C, UINT age in ms per scan.",
                               "Truthful stable input image, no forces. Outputs sampled after the ordered 20 ms scan.",
                               "Inline TON samples prior phase. First enabled ET=0, then +20 ms capped at rounded PT.",
                               "Disable clears ET/Q. Reset or standby halts. Held requests require a fresh edge."],
                  scope="Bounded ST source only. 不替代 IEC 61508 / ISO 13849 功能安全评审。")
    try:
        spec = validate_spec(spec)
        needed = minimum_bound(spec)
        k = needed if bound_k is None else bound_k
        report.update(bound_k=k, minimum_k=needed, resource_id=spec["resource_id"], scan_ms=spec["scan_ms"],
                      group=spec["group"], spec_sha256=sha256_hex(spec), st_sha256=sha256(source.encode()).hexdigest(),
                      bound_basis="One low scan, one rising edge, each TON at zero through PT inclusive, one reset scan.")
        if type(standby) is not bool or type(k) is not int or not needed <= k <= MAX_BOUND:
            raise ValueError("Invalid program mode or insufficient/excessive proof bound")
        if type(timeout_ms) is not int or not 0 < timeout_ms <= 60000:
            raise ValueError("Invalid proof timeout")
        program = parse(source, spec)
        report["status"] = _prove(z3, program, spec, standby, monotonic()+timeout_ms/1000, report)
        report["verified"] = report["status"] == "UNSAT"
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError, z3.Z3Exception) as exc:
        report["reason"] = str(exc)
    return report
