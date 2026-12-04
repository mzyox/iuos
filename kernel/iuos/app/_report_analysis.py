"""Explicit simulation-only POST. Authority comes from the host's exact-cut registry."""
import json
from math import isfinite

from iuos.domain import canonical_json
from ._prescriptions import prescribe
from .what_if_api import assess_hardening, check_archived_identity, cut_binding


def _limits(config):
    raw = config.raw_config
    fallback = raw.get("fuxa", {}).get("poll_stale_seconds", 10)
    stale = float(raw.get("southbound", {}).get("poll_stale_seconds", fallback))
    if not isfinite(stale) or stale <= 0:
        raise ValueError("poll_stale_seconds must be finite and positive")
    return dict(temperature_limit=config.max_spindle_temp_c, stale_seconds=stale)


def _prescribe(runtime, wire, body):
    if set(body) != {"analysis", "snapshot_id"}:
        raise ValueError("Prescription only accepts the retained snapshot ID")
    policies = runtime.config.raw_config.get("prescription_policies", {})
    policy = policies.get(wire["snapshot_id"])
    if policy is None:
        raise ValueError("No authorized business rules for this source cut")
    return prescribe(wire, json.loads(canonical_json(policy)), **_limits(runtime.config))


def _assess(runtime, wire, body):
    required = {"analysis", "snapshot_id", "plan_id", "cert_id", "decision", "seeds"}
    if not required <= body.keys() or body.keys() - required - {"duration_bp", "downtime"}:
        raise ValueError("Expected a certified plan, explicit selection and sample seeds")
    if any(type(body[k]) is not str for k in ("plan_id", "cert_id")) or not isinstance(body["decision"], dict):
        raise ValueError("Malformed robustness selection")
    seeds = body["seeds"]
    if type(seeds) is not list or not 1 <= len(seeds) <= 256 or any(type(x) is not int for x in seeds):
        raise ValueError("Expected 1 to 256 integer seeds")
    plan = runtime.plans.get(body["plan_id"])
    with runtime.coordinator._lock:
        cert = runtime.coordinator._certs.get(body["cert_id"])
    if (not plan or plan.snapshot_id != wire["snapshot_id"] or not cert or not cert.verified
            or cert.plan_id != plan.plan_id):
        raise ValueError("Missing verified baseline on the requested cut")
    return assess_hardening(wire, plan, cert, cut_binding(wire), body["decision"], seeds=seeds,
                            duration_bp=body.get("duration_bp", 1000), downtime=body.get("downtime"),
                            **_limits(runtime.config))


def run_analysis(session, body):
    runtime = session.runtime
    key = body.get("snapshot_id")
    if type(key) is not str or not key.strip() or body["analysis"] not in ("prescription", "robustness"):
        raise ValueError("Expected an explicit analysis and retained snapshot ID")
    with runtime.operation_lock:
        wire = runtime.plan_wire_cuts.get(key)
        previous = runtime.reports.unsuccessful_cut(key)
        if wire and previous and wire != previous:
            raise ValueError("The retained cuts disagree")
        wire = wire or previous
        if (not wire or wire["snapshot_id"] != key or wire["plant_namespace"] != session.plant
                or wire.get("source_id", session.plant) != session.source):
            raise ValueError("No matching retained planning cut")
        check_archived_identity(session.hub, wire)
        fn = _prescribe if body["analysis"] == "prescription" else _assess
        try:
            result = fn(runtime, wire, body)
        except (TypeError, KeyError, ValueError, OverflowError) as exc:
            raise ValueError("Analysis inputs or trusted evidence are incomplete") from exc
        report_id = runtime.reports.scenario(wire, body["analysis"], result, plan_id=body.get("plan_id"))
        return runtime.reports.page(runtime, {"report_id": report_id})["items"][0]
