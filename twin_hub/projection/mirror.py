"""Copy-on-write projections. Readers retain an internally consistent generation."""

from southbound_kit.mock_receiver.events import check_observations

from twin_hub.common import event_key, second
from .stations import station


def device_sample(sample):
    if sample.get("evidence_kind") in ("inferred", "logical_projection", "simulated"):
        return dict(sample, state="unknown", metrics={})
    return sample


def snapshot_state(snapshot):
    buffers = {b["buffer_id"]: b for b in snapshot["buffers"]}
    actual = {(r.get("unit_id"), r.get("resource_id")) for r in snapshot["executions"]
              if r.get("actual_starts_at") and r.get("state") == "running"}
    units = []
    for unit in snapshot["units"]:
        pos = unit["current_position"] or {}
        buffer = buffers.get(pos.get("ref_id"), {})
        bases = [value for value in (unit.get("evidence_kind"), unit.get("position_basis"),
                                     pos.get("evidence_kind"), buffer.get("position_basis")) if value]
        basis = "logical_projection" if any(b != "confirmed" for b in bases) else next(iter(bases), None)
        if not basis and (unit["unit_id"], pos.get("ref_id")) in actual:
            basis = "confirmed"
        units.append(dict(unit, evidence_kind="confirmed" if basis == "confirmed" else "logical_projection"))
    return dict(snapshot, units=units, telemetry=[device_sample(s) for s in snapshot["telemetry"]])


class Mirror:
    def __init__(self, state, clocks=None, stale_seconds=None, covered=None, last_key=None):
        self.state = state
        self.clocks = clocks or {}
        self.stale_seconds = stale_seconds
        self.covered = covered or {}
        self.last_key = tuple(last_key) if last_key is not None else None
        self.resources = {r["resource_id"] for r in state["resources"]}

    def normalized(self, route, body, covered):
        if covered:
            return None, [s["resource_id"] for s in body.get("samples", ())]
        if route == "ingest/station-events":
            if body.get("evidence_kind", "confirmed") != "confirmed":
                return None, []
            body, = check_observations(self.state, [], [(body, None)])
        if route != "ingest/telemetry":
            return body, []
        order, ignored, keep = event_key(body), [], []
        existing = {s["resource_id"]: s for s in self.state["telemetry"]}
        for sample in body["samples"]:
            rid = sample["resource_id"]
            if rid not in self.resources:
                raise ValueError("遥测资源未在绑定快照中登记")
            previous = existing.get(rid)
            clock = self.clocks.get(rid)
            if previous and (second(sample["observed_at"]), order) < (
                    second(previous["observed_at"]), tuple(clock or ())):
                ignored.append(rid)
            else:
                keep.append(device_sample(sample))
                existing[rid] = sample
        # Even a fully discarded batch advances the source frontier in both live and replay.
        return dict(body, samples=keep), ignored

    def apply(self, route, body):
        state, clocks = self.state, self.clocks
        if route == "ingest/station-events":
            state = station(state, body)
        elif route == "ingest/telemetry":
            samples = {s["resource_id"]: s for s in state["telemetry"]}
            clocks = dict(clocks)
            for sample in body["samples"]:
                rid = sample["resource_id"]
                samples[rid], clocks[rid] = sample, event_key(body)
            state = dict(state, telemetry=[samples[r] for r in sorted(samples)])
        marks = dict(state["event_watermarks"])
        stream = body["stream_id"]
        marks[stream] = max(marks.get(stream, 0), body["sequence_no"])
        state = dict(state, event_watermarks=marks)
        return Mirror(state, clocks, self.stale_seconds, self.covered, event_key(body))

    def view(self, at, stale_after):
        rows = []
        for s in self.state["telemetry"]:
            age = at - second(s["observed_at"])
            clock_anomaly = age < -stale_after
            stale = bool(s.get("telemetry_stale") or s["metrics"].get("stale") or age > stale_after or clock_anomaly)
            rows.append(dict(s, telemetry_stale=stale, clock_anomaly=clock_anomaly))
        return dict(self.state, telemetry=rows)
