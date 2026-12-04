"""Bind cockpit What-If requests to exact Plane B cuts and session-local results."""

import json
import re
from threading import RLock
from urllib.parse import parse_qs, urlsplit

from iuos.domain import canonical_json
from twin_hub.gateway import HubError, archived_cut, check_archived_identity, current_frontier
from twin_hub.gateway import stale_reasons, telemetry_signature, validate_frozen
from twin_hub.simulation import RunStore, cut_binding, verify_no_disturbance


def verified_replay(snapshot, plan, cert, source_binding, *, baseline_plan=None, temperature_limit=78, stale_seconds=10):
    """Run on the frozen wire under the same Z3 serialization as verify_plan, without dispatch rights."""
    from copy import deepcopy
    from ._verified_reference import recheck, reference
    category = "input_projection"
    try:
        wire = deepcopy(snapshot)
        original = cut_binding(wire)
        if original != source_binding:
            raise ValueError("The source wire changed after the planning cut")
        category = "model"
        recheck(wire, plan, cert, baseline_plan, temperature_limit, stale_seconds)
        category = "input_projection"
        expected = reference(wire, plan)
        expected["binding"] = cut_binding(wire)
        category = "simulation"
        result = verify_no_disturbance(wire, expected)
        return dict(result, source_binding=original, plan_id=plan.plan_id, cert_id=cert.cert_id)
    except (ValueError, KeyError, IndexError, AttributeError, TypeError, OverflowError) as exc:
        return dict(passed=False, category=category, reason=str(exc))


def assess_hardening(snapshot, plan, cert, source_binding, decision, *, seeds, duration_bp=1000,
                     downtime=None, budget_ms=10000, temperature_limit=78, stale_seconds=10):
    """Offline paired study. Only the two planning checks use the caller's serialized Z3 context."""
    from copy import deepcopy
    from ._scenarios import hardened_copy, solve_copy
    from ._verified_reference import reference
    original = deepcopy(snapshot)
    limits = dict(temperature_limit=temperature_limit, stale_seconds=stale_seconds)
    baseline = verified_replay(original, plan, cert, source_binding, **limits)
    if not baseline["passed"]:
        raise ValueError("Original candidate failed no-disturbance replay")
    derived, lineage = hardened_copy(original, decision)
    if plan.freeze_horizon_s or plan.baseline_plan_id or plan.has_baseline:
        raise ValueError("Hardening requires preservation of the complete baseline and frozen visits")
    revised, proof = solve_copy(derived, objective=plan.objective, allow_tardiness=plan.allow_tardiness, **limits)
    if proof is None or not proof.verified:
        return dict(status="NO_VERIFIED_SCENARIO", solver_status=revised.status,
                    lineage=lineage, dispatch_executable=False)
    checked = verified_replay(derived, revised, proof, lineage["derived"], **limits)
    if not checked["passed"]:
        raise ValueError("Selected scenario failed no-disturbance replay")
    a, b = reference(original, plan), reference(derived, revised)
    a["binding"], b["binding"] = cut_binding(original), cut_binding(derived)
    from twin_hub.simulation import paired_samples
    result = paired_samples(original, a, derived, b, seeds=seeds, duration_bp=duration_bp,
                            downtime=downtime, budget_ms=budget_ms)
    return dict(result, lineage=lineage, dispatch_executable=False, baseline_cert=cert.cert_id,
                scenario_cert=proof.cert_id, scenario_digest_verified=proof.plan_digest)


RUN_ROUTE = re.compile(r"what-if/runs(?:/([^/]+)(/frame)?)?")


def _mismatch():
    raise HubError(409, "SNAPSHOT_MISMATCH", "Candidate and baseline require the identical frozen wire snapshot")


def _plan_rows(plan, wire):
    rows = json.loads(canonical_json(plan.operations))
    definitions = {op["operation_id"] for op in wire["processes"]["operations"]}
    for row in rows:
        if wire["plant"]["planning_model"] == "flow_sequence" and row.get("unit_id") and row["operation_id"] not in definitions:
            row["operation_id"] = row["operation_id"].removesuffix("/" + row["unit_id"])
    if wire.get("topology", {}).get("batches"):
        phases = json.loads(canonical_json(plan.flow_result["batches"]))
        clocks = {b["batch_id"]: b for b in phases}
        for row in rows:
            if row.get("batch_id"):
                row["batch_phase"] = clocks[row["batch_id"]]
    scope = set(plan.order_ids) or {row["order_id"] for row in rows}
    unaffected = [row for row in wire["schedules"] if row["order_id"] not in scope]
    return unaffected + rows


def _frame_args(query):
    if set(query) not in ({"offset_s"}, {"at"}) or len(next(iter(query.values()))) != 1:
        raise ValueError("A frame requires one offset_s or at parameter")
    if "at" in query:
        return {"at": query["at"][0]}
    offset = query["offset_s"][0]
    if not re.fullmatch(r"[0-9]+", offset):
        raise ValueError("offset_s must be a non-negative integer")
    return {"offset_s": int(offset)}


def _check_allocations(rows):
    if not isinstance(rows, list):
        raise ValueError("Explicit What-If runs require a candidate_allocations array")
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"candidate_allocations[{index}] must be an object")
        for key in ("order_id", "operation_id"):
            if not isinstance(row.get(key), str) or not row[key]:
                raise ValueError(f"candidate_allocations[{index}].{key} must be a nonempty identifier")
        if row.get("unit_id") is not None and not isinstance(row["unit_id"], str):
            raise ValueError(f"candidate_allocations[{index}].unit_id must be text")
        if type(row.get("visit_index", 1)) is not int or row.get("visit_index", 1) < 1:
            raise ValueError(f"candidate_allocations[{index}].visit_index must be a positive integer")
        if any(k in row and not isinstance(row[k], str) for k in ("operation_instance_id", "route_version")):
            raise ValueError(f"candidate_allocations[{index}] requires text operation instance and route identifiers")
        ids = row.get("resource_ids", [])
        if not isinstance(ids, list) or not all(isinstance(rid, str) and rid for rid in ids):
            raise ValueError(f"candidate_allocations[{index}].resource_ids must contain resource identifiers")
        for key in ("start_s", "end_s", "duration_s", "quantity"):
            if row.get(key) is not None and type(row[key]) is not int:
                raise ValueError(f"candidate_allocations[{index}].{key} must be an integer")
        if row.get("quantity") is not None and row["quantity"] <= 0:
            raise ValueError(f"candidate_allocations[{index}].quantity must be positive")


class WhatIfSession:
    def __init__(self, runtime, hub):
        self.runtime, self.hub = runtime, hub
        self.store = RunStore()
        self.creation_cuts = {}
        self.lock = RLock()
        self.plant = runtime.config.plant_namespace
        pinned = hub.store.setting("source") if hub else None
        self.source = runtime.config.raw_config.get("southbound", {}).get("source_id", pinned or self.plant)

    def _known_cut(self, snapshot_id):
        with self.runtime.operation_lock:
            wire = self.runtime.plan_wire_cuts.get(snapshot_id)
        return wire or archived_cut(self.hub, snapshot_id) or self.store.snapshot(snapshot_id)

    def _plan_inputs(self, body, supplied, snapshot_id):
        with self.runtime.operation_lock:
            plan = self.runtime.plans.get(body["plan_id"])
            if plan is None:
                raise HubError(404, "PLAN_NOT_FOUND", "Unknown candidate plan")
            if not plan.snapshot_id or (snapshot_id is not None and plan.snapshot_id != snapshot_id):
                _mismatch()
            wire = self.runtime.plan_wire_cuts.get(plan.snapshot_id)
        if wire is None:
            wire = archived_cut(self.hub, plan.snapshot_id)
        if wire is None or (supplied is not None and supplied != wire):
            _mismatch()
        check_archived_identity(self.hub, wire)
        if "candidate_allocations" in body or "material_lot_allocations" in body:
            raise ValueError("plan_id already identifies the candidate allocations")
        rows = _plan_rows(plan, wire)
        scope = set(plan.order_ids) or {op.order_id for op in plan.operations}
        lots = json.loads(canonical_json(plan.material_lot_allocations))
        bindings = None
        if plan.assembly_rebindings:
            from iuos.domain.assembly_rebinding import project_bindings
            bindings = project_bindings(wire["units"], wire["assemblies"], plan.assembly_rebindings)
        return wire, rows, dict(material_lot_allocations=lots, lot_as_of=plan.as_of,
                                candidate_bindings=bindings,
                                lot_operations=[r for r in rows if r["order_id"] in scope])

    def _inputs(self, body):
        for key in ("plan_id", "snapshot_id"):
            if key in body and (not isinstance(body[key], str) or not body[key]):
                raise ValueError(f"{key} must be a nonempty identifier")
        supplied, sid = body.get("snapshot"), body.get("snapshot_id")
        if supplied is not None:
            if not isinstance(supplied, dict):
                raise ValueError("snapshot must be a protocol object")
            if sid is not None and sid != supplied.get("snapshot_id"):
                _mismatch()
            sid = supplied.get("snapshot_id")
        if "plan_id" in body:
            return self._plan_inputs(body, supplied, sid)
        _check_allocations(body.get("candidate_allocations"))
        if supplied is not None:
            validate_frozen(supplied, self.plant, self.source)
            with self.runtime.operation_lock:
                known = self.runtime.plan_wire_cuts.get(sid)
            if known is not None and supplied != known:
                _mismatch()
            check_archived_identity(self.hub, supplied)
            return supplied, body["candidate_allocations"], {"material_lot_allocations": body.get("material_lot_allocations")}
        if sid is None:
            raise ValueError("Provide a plan_id, snapshot, or snapshot_id")
        known = self._known_cut(sid)
        if known is None:
            raise HubError(404, "SNAPSHOT_NOT_FOUND", "No retained wire snapshot has this identifier")
        return known, body["candidate_allocations"], {"material_lot_allocations": body.get("material_lot_allocations")}

    def create(self, body):
        wire, candidate, claims = self._inputs(body)
        if wire["plant_namespace"] != self.plant or wire.get("source_id", self.plant) != self.source:
            raise HubError(409, "SCOPE_MISMATCH", "Frozen snapshot belongs to another plant or source")
        options = {k: body[k] for k in ("assumptions", "plan_id", "title", "notes") if k in body}
        if "assumptions" in options and not isinstance(options["assumptions"], dict):
            raise ValueError("assumptions must be an object")
        windows = options.get("assumptions", {}).get("ad_hoc_unavailable_windows", [])
        if not isinstance(windows, list) or not all(isinstance(w, dict) for w in windows):
            raise ValueError("ad_hoc_unavailable_windows must be an array of resource windows")
        for name in ("title", "notes"):
            if name in options and not isinstance(options[name], str):
                raise ValueError(f"{name} must be text")
        with self.lock:
            mirror = self.hub.published[0] if self.hub else None
            try:
                run = self.store.create(wire, candidate, **options, **claims)
            except (KeyError, TypeError, OverflowError) as exc:
                raise ValueError(f"Invalid What-If inputs ({exc})") from exc
            mirror_id = mirror.state["snapshot_id"] if mirror else None
            self.creation_cuts[run["run_id"]] = mirror_id, telemetry_signature(wire["telemetry"])
            if archive := getattr(self.runtime, "reports", None):
                archive.scenario(wire, "what_if", run, plan_id=options.get("plan_id"))
        return run

    def _annotate(self, run, frontier):
        with self.lock:
            previous, telemetry = self.creation_cuts[run["run_id"]]
        reasons = stale_reasons(run, frontier, previous, telemetry)
        return dict(run, stale_simulation=bool(reasons), stale_reasons=reasons,
                    status="STALE_SIMULATION" if reasons else run.get("status", "READY"))

    def request(self, handler, route, packet):
        run_id, frame = route.groups()
        query = parse_qs(urlsplit(handler.path).query, keep_blank_values=True)
        if not frame and query:
            raise ValueError("Unexpected What-If query parameter")
        if handler.command == "POST":
            body = packet(handler)
            if "analysis" in body:
                from ._report_analysis import run_analysis
                return run_analysis(self, body)
            result = self.create(body)
        elif run_id is None:
            summaries = self.store.list()
            if not summaries:
                return []
            frontier = current_frontier(self.hub, self.source)
            return [self._annotate(run, frontier) for run in summaries]
        else:
            try:
                result = self.store.frame(run_id, **_frame_args(query)) if frame else self.store.get(run_id)
            except KeyError as exc:
                raise HubError(404, "RUN_NOT_FOUND", "Unknown What-If run") from exc
        return self._annotate(result, current_frontier(self.hub, self.source))
