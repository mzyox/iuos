"""Seek to the latest valid cut, then fold journal deltas in protocol order."""

import json
import zlib

from southbound_kit.mock_receiver.wire import digest
from twin_hub.common import HubError, timestamp
from twin_hub.projection.mirror import Mirror


def _apply(mirror, route, delta):
    body = json.loads(delta)
    if route == "ingest/telemetry":
        # Re-evaluate each resource against this cut, including a replacement snapshot.
        body["samples"] = [s for s in body["samples"] if s["resource_id"] in mirror.resources]
        body, _ = mirror.normalized(route, body, False)
    return mirror.apply(route, body)


def fold_uncovered(store, authority, at, serial=None):
    mirror = authority
    for *_, route, delta in store.uncovered(at, authority.covered, serial):
        mirror = _apply(mirror, route, delta)
    return mirror


def _frame(store, at, *, snapshot_only=False):
    kind_filter = "AND kind='snapshot'" if snapshot_only else ""
    frame = store.db.execute(f"""SELECT at,serial,kind,payload,state_sha256 FROM frames WHERE at<=? {kind_filter}
        ORDER BY at DESC,rowid DESC LIMIT 1""", (at,)).fetchone()
    if not frame:
        raise HubError(404, "NO_KEYFRAME", "该时刻没有可回放的关键帧")
    cut, serial, kind, payload, checksum = frame
    fields = json.loads(zlib.decompress(payload))
    if isinstance(fields, dict):
        authority = Mirror(*fields["authority"])
        mirror = fold_uncovered(store, authority, cut, serial)
    else:
        mirror = Mirror(*fields)
        if len(fields) == 4:  # Older projected frames did not persist their last protocol key.
            rows = store.uncovered(cut, mirror.covered, serial)
            mirror.last_key = rows[-1][:4] if rows else None
        authority = mirror if kind == "snapshot" and mirror.last_key is None else None
    if mirror.stale_seconds is not None and digest(mirror.view(cut, mirror.stale_seconds)) != checksum:
        # Older partial frames hashed the unfiltered fold. Verify that exact
        # projection for compatibility, but always serve the corrected mirror.
        if isinstance(fields, dict) and "telemetry_order" not in fields:
            legacy = authority
            for *_, route, delta in store.uncovered(cut, authority.covered, serial):
                legacy = legacy.apply(route, json.loads(delta))
            if digest(legacy.view(cut, legacy.stale_seconds)) == checksum:
                return cut, serial, kind, mirror, authority
        raise HubError(500, "KEYFRAME_CORRUPT", "关键帧内容摘要不匹配")
    return cut, serial, kind, mirror, authority


def reconstruct(store, at):
    cut, serial, kind, mirror, authority = _frame(store, at)
    for row in store.after_frame(at, cut, serial, mirror.covered):
        if mirror.last_key is not None and row[:4] < mirror.last_key:
            if kind != "snapshot":
                *_, authority = _frame(store, at, snapshot_only=True)
            if authority is None:
                raise HubError(409, "SNAPSHOT_REQUIRED", "旧版部分快照缺少原始切面，无法重排事件")
            return fold_uncovered(store, authority, at)
        mirror = _apply(mirror, row[4], row[5])
    return mirror


def active(gaps, at):
    instant = timestamp(at)
    return [g for g in gaps if g["start_at"] <= instant <= g["end_at"]]


def replay(store, at, stale_seconds):
    mirror = reconstruct(store, at)
    state = mirror.view(at, stale_seconds if mirror.stale_seconds is None else mirror.stale_seconds)
    return dict(mode="replay", at=timestamp(at), state=state, state_sha256=digest(state),
                active_gaps=active(store.gaps(), at))
