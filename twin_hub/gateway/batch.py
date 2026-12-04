"""Projection changes held locally until the SQLite write transaction commits."""

import hashlib
import json
from time import time
from uuid import uuid4

from southbound_kit.mock_receiver.wire import encode
from twin_hub.common import event_key, second, timestamp
from twin_hub.replay.history import reconstruct
from .observations import event_anchor


class Batch:
    def __init__(self, hub):
        self.store, self.mirror = hub.store, hub.hot
        self.head, self.count = hub.head_at, hub.count
        self.interval, self.stale = hub.interval, hub.stale_seconds
        self.notices = []

    def append(self, route, packet, *, gap=None, until=None, authoritative=None):
        payload = encode(packet)
        checksum = hashlib.sha256(payload).hexdigest()
        if duplicate := self.store.duplicate(route, packet, checksum):
            return duplicate
        body = json.loads(payload)
        source = body["source_id"]
        key = event_key(body)
        occurred, stream, number, eid = key
        acked, baseline, last_at = self.store.offset(source, stream)
        at = max(occurred, second(self.mirror.state["as_of"]))
        if until is not None:
            at = min(at, until)
        try:
            delta, ignored = self.mirror.normalized(route, body, number <= baseline)
        except ValueError:
            if not authoritative:
                raise
            # The retained observation names an entity first introduced by this cut.
            # Keep its original evidence visible before its master data becomes available.
            authoritative.normalized(route, body, False)
            self.store.anchor(eid, occurred, "awaiting_snapshot", body.get("unit_id", stream))
            delta, ignored = None, []
        acked = number if number == acked + 1 else acked
        receipt = dict(receipt_id=str(uuid4()), event_id=eid, received_at=timestamp(int(time())),
                       replayed=False, acked_sequence_no=acked, late_ignored=bool(ignored))
        if route == "ingest/telemetry":
            receipt.update(accepted=len(body["samples"]), late_resource_ids=ignored)
        if gap:
            receipt["sequence_gap"] = gap
        # A sample ignored at the current head may still win at an earlier replay cut.
        retained = body if route == "ingest/telemetry" and delta is not None else delta
        self.store.insert(route, body, payload, checksum, retained, receipt, at)
        self.store.advance(source, stream, acked, baseline, max(last_at, at))
        if delta is not None:
            self.apply(route, delta, at, key)
            event_anchor(self.store, route, delta, occurred)
            self.notices.append(dict(event_id=eid, stream_id=stream, sequence_no=number))
        elif route == "ingest/domain-events":
            event_anchor(self.store, route, body, occurred)
        self.head = max(self.head, at)
        return receipt

    def apply(self, route, delta, at, key):
        if at < self.head or (self.mirror.last_key is not None and key < self.mirror.last_key):
            self.store.db.execute("DELETE FROM frames WHERE kind='periodic' AND at>=?", (at,))
            self.mirror = reconstruct(self.store, max(self.head, at))
        else:
            self.mirror = self.mirror.apply(route, delta)
        self.count += 1
        if self.count % self.interval == 0:
            self.store.frame(max(at, self.head), self.mirror, "periodic", self.stale)
