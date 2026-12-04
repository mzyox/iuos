"""Read-only access to frozen protocol payloads and current authority frontiers."""

import json

from southbound_kit.mock_receiver.topology import validate_topology
from southbound_kit.mock_receiver.validation import validate
from southbound_kit.mock_receiver.wire import digest
from twin_hub.common import HubError, second
from twin_hub.projection.mirror import device_sample


def validate_frozen(view, plant, source):
    validate("snapshot", view)
    if (view["plant_namespace"] != plant or view["plant"]["plant_namespace"] != plant
            or view.get("source_id", plant) != source):
        raise HubError(409, "SCOPE_MISMATCH", "Snapshot plant or source differs from the configured authority")
    validate_topology(view, require_business_evidence=False)


def archived_cut(hub, snapshot_id):
    if hub is None:
        return None
    with hub.lock:
        wire = hub.store.frozen_snapshot(snapshot_id)
        if wire is not None or hub.store.snapshot_digest(snapshot_id) is None:
            return wire
    # T2 journals retain only the digest. Recover a matching current cut without refreshing the journal.
    view = hub.reader.snapshot()
    if view["snapshot_id"] != snapshot_id:
        return None
    check_archived_identity(hub, view)
    return view


def check_archived_identity(hub, view):
    if hub is None:
        return
    with hub.lock:
        checksum = hub.store.snapshot_digest(view["snapshot_id"])
    if checksum is not None and checksum != digest(view):
        raise HubError(409, "SNAPSHOT_MISMATCH", "Supplied snapshot differs from the authoritative wire cut")


def _sample_positions(hub, source, offsets):
    """Identify the last Plane A event actually applied to each resource in this mirror."""
    clocks = hub.hot.clocks if hub.hot else {}
    owners = {}
    if clocks and any(owner != source for owner, _ in offsets):
        ids = json.dumps([clock[3] for clock in clocks.values()])
        owners = dict(hub.store.db.execute("SELECT id,source FROM events WHERE id IN (SELECT value FROM json_each(?))",
                                           (ids,)))
    return {rid: (owners.get(eid, source), stream, seq) for rid, (_, stream, seq, eid) in clocks.items()}


def current_frontier(hub, source):
    """Read Plane B without synchronizing the hub, then sample committed Plane A offsets."""
    if hub is None:
        return None, None, {}, {}
    try:
        current = hub.reader.snapshot()
        if current.get("source_id", current["plant_namespace"]) != source:
            current = None
    except (OSError, ValueError):
        current = None
    with hub.lock:
        mirror = hub.hot.state if hub.hot else None
        offsets = {(s, stream): n for s, stream, n in hub.store.db.execute("SELECT source,stream,acked FROM offsets")}
        positions = _sample_positions(hub, source, offsets)
    return current, mirror, offsets, positions


def _readings(samples):
    """Index physical readings and reported freshness independently of observation time."""
    result = {}
    for sample in samples:
        metrics = dict(sample["metrics"])
        stale = bool(metrics.pop("stale", False) or sample.get("telemetry_stale"))
        result[sample["resource_id"]] = (sample["state"], sample["alarm_code"], sample["cycle_elapsed_s"],
                                         metrics, stale, sample.get("evidence_kind", "confirmed"))
    return result


def telemetry_signature(samples):
    """Freeze both the wire values and the projection used by the Plane A mirror."""
    return _readings(samples), _readings(map(device_sample, samples))


def _telemetry_changes(frozen, view, resource_ids=None):
    readings = _readings(view["telemetry"])
    ids = frozen.keys() | readings.keys() if resource_ids is None else resource_ids
    return {"telemetry." + rid for rid in ids if frozen.get(rid) != readings.get(rid)}


def _revision_changes(frozen, view):
    revisions = view["revisions"]
    return {"revisions." + key for key in frozen.keys() | revisions.keys() if frozen.get(key) != revisions.get(key)}


def stale_reasons(run, frontier, mirror_at_creation, frozen_telemetry):
    current, mirror, offsets, positions = frontier
    wire_readings, mirror_readings = frozen_telemetry
    source = run.get("source_id", run["plant_namespace"])
    marks, revisions = run["event_watermarks"], run["revisions"]

    def beyond_cut(owner, stream, seq):
        return seq > (marks.get(stream, 0) if owner == source else 0)

    reasons = {f"event_watermarks.{owner}.{stream}" for (owner, stream), seq in offsets.items()
               if stream != "telemetry" and beyond_cut(owner, stream, seq)}
    if current is None:
        reasons.add("authority_unavailable")
    else:
        reasons.update("event_watermarks." + key for key in marks.keys() | current["event_watermarks"].keys()
                       if key != "telemetry" and marks.get(key, 0) != current["event_watermarks"].get(key, 0))
        reasons.update(_revision_changes(revisions, current))
        reasons.update(_telemetry_changes(wire_readings, current))
    if mirror is not None:
        elapsed = second(mirror["as_of"]) - second(run["as_of"])
        newer = elapsed > 0 or (elapsed == 0 and mirror["snapshot_id"] != mirror_at_creation)
        if newer:
            reasons.update(_revision_changes(revisions, mirror))
        ids = None
        if not newer and mirror["snapshot_id"] != run["snapshot_id"]:
            # An uncached cut can overtake the mirror base. Only post-cut pushes are evidence of drift.
            ids = {rid for rid, position in positions.items() if beyond_cut(*position)}
        if ids is None or ids:
            reasons.update(_telemetry_changes(mirror_readings, mirror, ids))
    return sorted(reasons)
