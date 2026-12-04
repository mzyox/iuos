"""Session-scoped comparisons. The simulator has no gateway, database or adapter handle."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import RLock
from uuid import uuid4

from twin_hub.common import HubError, second, timestamp

from .engine import simulate_track
from .metrics import measure
from .lot_claims import validate_claims
from .playback import frame


def _delta(before, after):
    return {k: _delta(v, after[k]) if isinstance(v, dict) else after[k] - v for k, v in before.items()}


def _direction(delta, incomplete=False):
    def label(value, higher):
        if isinstance(value, dict):
            return {k: label(v, higher) for k, v in value.items()}
        if value == 0:
            return "unchanged"
        return "improved" if (value > 0) == higher else "worsened"
    return {k: "indeterminate" if incomplete and k in ("makespan_s", "tardiness_s")
            else label(v, k in ("throughput_units", "utilization")) for k, v in delta.items()}


def _report(snapshot, raw, end):
    metrics, details = measure(snapshot, raw, end)
    blocked = {k: s for k, s in details["blocking_by_buffer"].items() if s}
    bottlenecks = dict(blocking_by_buffer=blocked, starvation_by_reason=details["starvation_by_reason"],
                       unmet_materials=details["unmet_materials"], tardy_orders=details["tardy_orders"],
                       open_waits=details["waits"], sequence_violations=raw["violations"])
    details.update(operations=raw["operations"], violations=raw["violations"], events=raw["events"],
                   material_lot_allocations=raw["material_lot_allocations"],
                   wait_transitions=raw["waits"])
    if "handoffs" in raw:
        details["handoffs"] = raw["handoffs"]
    if "batches" in raw:
        details["batches"] = raw["batches"]
    return metrics, details, bottlenecks


def _anchors(raw):
    anchors = {}
    for event in raw["events"]:
        if event["offset_s"] >= 0:
            anchors.setdefault(event["kind"], event)
    return list(anchors.values())


@dataclass
class _Run:
    snapshot: dict
    candidate_snapshot: dict
    tracks: dict
    summary: dict
    report: dict


class RunStore:
    def __init__(self):
        self._runs = {}
        self._snapshots = {}
        self._lock = RLock()

    def snapshot(self, snapshot_id):
        with self._lock:
            return deepcopy(self._snapshots.get(snapshot_id))

    def create(self, snapshot, candidate_allocations, assumptions=None, plan_id=None, title=None, notes=None,
               material_lot_allocations=None, lot_operations=None, lot_as_of=None, candidate_bindings=None):
        frozen = deepcopy(snapshot)
        candidate_cut = frozen
        if candidate_bindings is not None:
            units, assemblies = deepcopy(candidate_bindings)
            candidate_cut = dict(frozen, units=units, assemblies=assemblies)
        assumptions = deepcopy({} if assumptions is None else assumptions)
        if not isinstance(assumptions, dict) or assumptions.keys() - {
                "ad_hoc_unavailable_windows", "material_delays", "horizon_s"}:
            raise ValueError("Expected horizon_s, material_delays or ad_hoc_unavailable_windows assumptions")
        if not isinstance(candidate_allocations, list) or not all(isinstance(r, dict) for r in candidate_allocations):
            raise ValueError("candidate_allocations must be an array of allocation objects")
        if any(r.get("snapshot_id", frozen["snapshot_id"]) != frozen["snapshot_id"] for r in candidate_allocations):
            raise HubError(409, "SNAPSHOT_MISMATCH", "Candidate allocation belongs to a different snapshot")
        pins = None
        if material_lot_allocations is not None:
            scope = candidate_allocations if lot_operations is None else lot_operations
            pins = validate_claims(candidate_cut, scope, material_lot_allocations, as_of=lot_as_of)
        tracks = {"baseline": simulate_track(frozen, deepcopy(frozen["schedules"]), assumptions),
                  "candidate": simulate_track(candidate_cut, deepcopy(candidate_allocations), assumptions, pins)}
        run_id = uuid4().hex
        cut = second(frozen["as_of"])
        end = max(track["end_s"] for track in tracks.values())
        summary = {k: frozen[k] for k in ("snapshot_id", "plant_namespace", "as_of", "consistency",
                                          "revisions", "event_watermarks")}
        summary.update(run_id=run_id, created_at=datetime.now(UTC).isoformat(), plan_id=plan_id, title=title,
                       source_id=frozen.get("source_id", frozen["plant_namespace"]), mode="what_if",
                       evidence_kind="simulated", status="READY", stale_simulation=False, stale_reasons=[])
        report = dict(metrics={}, tracks={}, bottlenecks={}, assumptions=assumptions, notes=notes,
                      timeline=dict(start_at=frozen["as_of"], end_at=timestamp(cut + end), end_s=end,
                                    horizon_s=assumptions.get("horizon_s", frozen["plant"]["horizon_s"]),
                                    forecast_horizon_s=tracks["baseline"]["horizon_s"], anchors={}))
        for name, track in tracks.items():
            metrics, details, bottlenecks = _report(candidate_cut if name == "candidate" else frozen, track, end)
            report["metrics"][name], report["tracks"][name], report["bottlenecks"][name] = metrics, details, bottlenecks
            report["timeline"]["anchors"][name] = _anchors(track)
        delta = _delta(report["metrics"]["baseline"], report["metrics"]["candidate"])
        report["metrics"]["delta"] = delta
        report["improvement_direction"] = _direction(delta, any(v["incomplete_operations"]
                                                                for v in report["tracks"].values()))
        with self._lock:
            known = self._snapshots.setdefault(frozen["snapshot_id"], frozen)
            if known != frozen:
                raise HubError(409, "SNAPSHOT_MISMATCH", "Snapshot identifier already binds a different wire cut")
            self._runs[run_id] = _Run(known, candidate_cut if candidate_bindings is not None else known, tracks, summary, report)
        return self.get(run_id)

    def _run(self, run_id):
        with self._lock:
            return self._runs[run_id]

    def list(self):
        with self._lock:
            return [deepcopy(r.summary) for r in reversed(self._runs.values())]

    def get(self, run_id):
        run = self._run(run_id)
        return deepcopy({**run.summary, **run.report})

    def frame(self, run_id, offset_s=None, at=None):
        run = self._run(run_id)
        if (offset_s is None) == (at is None):
            raise ValueError("A frame requires exactly one offset_s or at")
        cut = second(run.snapshot["as_of"])
        offset = second(at) - cut if at is not None else offset_s
        if type(offset) is not int or not 0 <= offset <= run.report["timeline"]["end_s"]:
            raise ValueError("Frame time falls outside the simulated interval")
        result = deepcopy(run.summary)
        result.update(offset_s=offset, at=timestamp(cut + offset))
        for name, track in run.tracks.items():
            result[name] = frame(run.candidate_snapshot if name == "candidate" else run.snapshot, track, offset)
        return result
