"""Versioned mapped controller. A scan is exactly 20 ms under the fixed emitter profile."""

from collections.abc import Mapping
import json
import re

from iuos.domain import canonical_json, sha256_hex


MAX_BOUND = 64
FLAGS = ("MachineReady", "InterlockOk", "StopOk", "Connected", "Request", "Reset", "Standby")
WORDS = {"TempDeciC": "INT", "AgeMs": "UINT"}
COMMANDS = ("LoadCmd", "StartCycle", "UnloadCmd")
TIMERS = ("Load", "Run", "Unload")
_LIMITS = {"max_temp_deci_c": 32767, "stale_ms": 65535, "load_ms": 1200, "run_ms": 1200, "unload_ms": 1200}
_FIELDS = {"version", "resource_id", "group", "initial", "scan_ms", "inputs", "outputs", *_LIMITS}


def _address(value, kind):
    suffix = r"\.[0-7]" if kind.endswith("X") else ""
    if not isinstance(value, str) or not re.fullmatch(r"%" + kind + r"(?:0|[1-9][0-9]{0,2})" + suffix, value):
        raise ValueError("Unmapped or unsupported control channel")
    return value


def _channels(spec):
    for name in (*FLAGS, *WORDS):
        io = spec["inputs"][name]
        choices = ("active_high", "active_low") if name in FLAGS else ("direct",)
        if not isinstance(io, dict) or set(io) != {"source", "polarity"} or io["polarity"] not in choices:
            raise ValueError("Unknown control source or polarity")
        yield _address(io["source"], "MX" if name in FLAGS else "MW")
    for name in COMMANDS:
        yield _address(spec["outputs"][name], "QX")


def _bound(spec):
    return 3 + sum(1 + (spec[t.lower()+"_ms"]+19)//20 for t in TIMERS)


def validate_spec(spec):
    if not isinstance(spec, Mapping) or set(spec) != _FIELDS:
        raise ValueError("Incomplete or unsupported controller specification")
    spec = json.loads(canonical_json(spec))
    members = spec["group"]
    if (spec["version"] != "iuos.st.machine.v1" or spec["initial"] != "IDLE"
            or type(spec["scan_ms"]) is not int or spec["scan_ms"] != 20
            or not isinstance(members, list) or not all(isinstance(x, str) and x.strip() == x and x for x in members)
            or members != sorted(set(members)) or spec["resource_id"] not in members
            or not isinstance(spec["inputs"], dict) or set(spec["inputs"]) != {*FLAGS, *WORDS}
            or not isinstance(spec["outputs"], dict) or set(spec["outputs"]) != set(COMMANDS)):
        raise ValueError("Invalid controller scope, cold start, fixed task or channel set")
    if (any(type(spec[k]) is not int or not 0 < spec[k] <= limit for k, limit in _LIMITS.items())
            or _bound(spec) > MAX_BOUND):
        raise ValueError("Invalid unsigned threshold or scan horizon")
    channels = list(_channels(spec))
    if len(set(channels)) != len(channels):
        raise ValueError("Aliased control channels")
    return spec


def validate_group(specs):
    rows = sorted(map(validate_spec, specs), key=lambda s: s["resource_id"])
    ids = [r["resource_id"] for r in rows]
    channels = [channel for r in rows for channel in _channels(r)]
    if not rows or any(r["group"] != ids for r in rows) or len(channels) != len(set(channels)):
        raise ValueError("Controller group is incomplete or has channel conflicts")
    return rows


def minimum_bound(spec):
    return _bound(validate_spec(spec))


def _ton(name, phase):
    # Non-retentive inline TON. The installed compiler has no built-in TON library.
    return [f"{name}In := Allowed AND (Phase = {phase});",
            f"IF NOT {name}In THEN", f"    {name}ET := 0;",
            f"ELSIF {name}Prev AND ({name}ET < {name}PT) THEN", f"    {name}ET := {name}ET + 20;",
            "END_IF;", f"{name}Prev := {name}In;", f"{name}Q := {name}In AND ({name}ET >= {name}PT);"]


def _declarations(spec):
    yield "VAR"
    for name, kind in [*((n, "BOOL") for n in FLAGS), *WORDS.items()]:
        yield f"    {name} AT {spec['inputs'][name]['source']} : {kind};"
    for name in COMMANDS:
        yield f"    {name} AT {spec['outputs'][name]} : BOOL;"
    yield "    Phase : UINT := 0;"
    yield "    Previous : BOOL := TRUE;"
    for name in ("Demand", "Allowed"):
        yield f"    {name} : BOOL := FALSE;"
    for name in TIMERS:
        for field in ("In", "Prev", "Q"):
            yield f"    {name}{field} : BOOL := FALSE;"
        yield f"    {name}ET : UINT := 0;"
    yield "END_VAR"
    yield "VAR CONSTANT"
    for name in TIMERS:
        pt = ((spec[name.lower()+"_ms"]+19)//20)*20
        yield f"    {name}PT : UINT := {pt};"
    yield "END_VAR"


def generate_machine(spec, *, standby=False):
    spec = validate_spec(spec)
    if type(standby) is not bool:
        raise ValueError("Expected an explicit Boolean program mode")

    def signal(name, invert=False):
        low = spec["inputs"][name]["polarity"] == "active_low"
        return ("NOT " if low != invert else "") + name

    rows = ["PROGRAM IUOS_" + sha256_hex(spec["resource_id"])[:24], *_declarations(spec)]
    terms = ["FALSE" if standby else "TRUE", *(signal(n) for n in FLAGS[:4]),
             signal("Reset", True), signal("Standby", True), f"(TempDeciC < {spec['max_temp_deci_c']})",
             f"(AgeMs < {spec['stale_ms']})"]
    rows.extend(["Allowed := " + " AND ".join(terms) + ";", f"Demand := {signal('Request')};"])
    for phase, name in enumerate(TIMERS, 1):
        rows.extend(_ton(name, phase))
    rows.extend(["IF NOT Allowed THEN", "    Phase := 0;",
                 "ELSIF (Phase = 0) AND Demand AND NOT Previous THEN", "    Phase := 1;"])
    for phase, name in enumerate(TIMERS, 1):
        rows.extend([f"ELSIF (Phase = {phase}) AND {name}Q THEN", f"    Phase := {(phase+1) % 4};"])
    rows.extend(["END_IF;", "Previous := Demand;"])
    rows.extend(f"{name} := (Phase = {phase});" for phase, name in enumerate(COMMANDS, 1))
    return "\n".join([*rows, "END_PROGRAM", ""])


def prove_machine(z3, source, spec, *, standby=False, bound_k=None, timeout_ms=5000):
    from ._st_bmc import prove
    return prove(z3, source, spec, standby, bound_k, timeout_ms)


def replay_trace(source, spec, trace, *, standby=False):
    from ._st_properties import concrete
    from ._st_scan import parse
    spec = validate_spec(spec)
    if type(standby) is not bool or not 0 < len(trace) <= MAX_BOUND:
        raise ValueError("Expected a nonempty finite witness")
    actual = concrete(parse(source, spec), spec, standby, [dict(step["inputs"]) for step in trace])
    if canonical_json(actual) != canonical_json(trace):
        raise ValueError("Counterexample differs from the parsed source replay")
    return sorted({name for step in actual for name in step["violations"]})
