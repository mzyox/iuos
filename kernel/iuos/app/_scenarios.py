"""Bounded, isolated planning copies. No adapters are called to persist or approve a result."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta

from iuos.adapters.southbound_client import validate_wire
from iuos.adapters.southbound_graph import graph_from_cut
from iuos.domain import sha256_hex
from iuos.domain.plan_identity import candidate_id
from iuos.engine.solver import plan_schedule
from iuos.engine.verifier import verify_plan


def _binding(wire):
    from .what_if_api import cut_binding
    return cut_binding(wire)


def derive(source, changed, selection):
    if source is changed or changed == source:
        raise ValueError("A scenario must change a separate planning cut")
    original = _binding(source)
    address = sha256_hex([original, selection, changed])
    changed["snapshot_id"] = "scenario-" + address
    validate_wire(changed["protocol_version"], "snapshot", changed)
    return changed, dict(source=original, derived=_binding(changed), selection=deepcopy(selection),
                         dispatch_executable=False, scenario_id=changed["snapshot_id"])


def hardened_copy(source, decision):
    keys = {"selected_by", "rule_version", "reason", "resource_id", "source_binding", "start_s", "end_s"}
    if (not isinstance(decision, dict) or set(decision) != keys or decision["rule_version"] != "reserve-window.v1"
            or decision["source_binding"] != _binding(source)):
        raise ValueError("An explicit planner selection on the source cut is required")
    for k in ("selected_by", "reason", "resource_id"):
        if not isinstance(decision[k], str) or not decision[k].strip() or len(decision[k]) > 160:
            raise ValueError("Missing or invalid scenario provenance")
    start, end = decision["start_s"], decision["end_s"]
    changed = deepcopy(source)
    shift = datetime.fromisoformat(source["plant"]["shift_start"])
    cutoff = (datetime.fromisoformat(source["as_of"]) - shift).total_seconds()
    if (type(start) is not int or type(end) is not int
            or not max(0, cutoff) <= start < end <= source["plant"]["horizon_s"]):
        raise ValueError("Invalid reserve window")
    matches = [r for r in changed["resources"] if r["resource_id"] == decision["resource_id"]]
    if len(matches) != 1:
        raise ValueError("Reserve window needs one known parent resource")
    row = matches[0]
    span = [(shift + timedelta(seconds=t)).isoformat() for t in (start, end)]
    for a, b in row.get("unavailable_windows", ()):
        if datetime.fromisoformat(a) < datetime.fromisoformat(span[1]) and datetime.fromisoformat(b) > datetime.fromisoformat(span[0]):
            raise ValueError("Reserve window overlaps an existing outage")
    row.setdefault("unavailable_windows", []).append(span)
    return derive(source, changed, decision)


def solve_copy(wire, *, seconds=5, objective=None, temperature_limit=78, stale_seconds=10, allow_tardiness=False):
    if not wire["snapshot_id"].startswith("scenario-"):
        raise ValueError("Expected a derived planning copy")
    graph = graph_from_cut(wire, temperature_limit, stale_seconds)
    candidate = plan_schedule(graph, as_of=wire["as_of"], objective=objective, max_solve_seconds=seconds,
                              allow_tardiness=allow_tardiness)
    isolated = replace(candidate, dispatch_executable=False)
    plan = replace(isolated, plan_id=candidate_id(isolated))
    proof = verify_plan(plan, graph, max_spindle_temp_c=temperature_limit) if plan.feasible else None
    return plan, proof
