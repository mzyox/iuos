"""Receive registered v1 events, repair discontinuities, publish committed views."""

import hashlib
import json
from copy import deepcopy
from threading import RLock
from time import time

from southbound_kit.mock_receiver.validation import ValidationError, validate
from southbound_kit.mock_receiver.wire import base_url, encode
from twin_hub.common import HubError, second, timestamp
from twin_hub.journal.store import Store
from twin_hub.journal.queries import read_view
from twin_hub.projection.live import LiveEncoder
from twin_hub.projection.mirror import Mirror, snapshot_state
from twin_hub.replay.history import active, fold_uncovered, reconstruct, replay
from .backfill import checked_record, records_to_cut
from .batch import Batch
from .observations import snapshot_anchors
from .reader import Reader


SCHEMAS = {"register": "register", "ingest/telemetry": "telemetry",
           "ingest/station-events": "station_event", "ingest/domain-events": "domain_event"}


class TwinHub:
    def __init__(self, state_dir, plant_namespace, adapter_url, publish=None, *,
                 poll_stale_seconds=10, keyframe_interval=200, source_ids=()):
        if keyframe_interval < 1 or poll_stale_seconds < 0:
            raise ValueError("关键帧间隔或遥测过期阈值无效")
        if not isinstance(source_ids, (list, tuple)) or not all(isinstance(s, str) and s for s in source_ids):
            raise ValueError("source_ids 需要明确的来源编号列表")
        self.source_ids = frozenset(source_ids)
        self.reader = Reader(plant_namespace, adapter_url)
        self.plant = plant_namespace
        self.store = Store(state_dir, self.plant, self.reader.url)
        self.lock = RLock()
        self.stale_seconds, self.interval = poll_stale_seconds, keyframe_interval
        self.publish, self.encoder = publish, LiveEncoder()
        self.hot = None
        self._load()

    def _load(self):
        _, at = self.store.extent()
        self.head_at = at
        self.count = 0
        if at is not None:
            self.hot = reconstruct(self.store, at)
            self.count = self.store.db.execute("SELECT COUNT(*) FROM events WHERE delta IS NOT NULL").fetchone()[0]
        self.gaps = self.store.gaps()
        self.published = (self.hot, self.gaps)

    def close(self):
        with self.lock:
            self.store.db.close()

    def _notice(self, **data):
        if self.publish:
            self.publish("twin.updated", dict(plant_namespace=self.plant, **data))

    def _snapshot(self, view, *, pending=None, source=None):
        origin = view.get("source_id", self.plant)
        source = source or origin
        if origin != source or self._foreign_scope(origin):
            raise HubError(409, "SCOPE_MISMATCH", "恢复快照的数据源不匹配")
        bound = self.store.setting("source")
        if bound is not None and origin != bound and origin not in self.source_ids:
            raise HubError(403, "SOURCE_FORBIDDEN", "快照来源未绑定")
        at, sid = second(view["as_of"]), view["snapshot_id"]
        if self.hot and at < second(self.hot.state["as_of"]):
            raise HubError(409, "SNAPSHOT_DRIFT", "恢复快照早于前一权威切面")
        marks = view["event_watermarks"]
        db = self.store.db
        db.execute("INSERT OR IGNORE INTO config VALUES('source',?)", (origin,))
        for stream, baseline in db.execute("SELECT stream,baseline FROM offsets WHERE source=?", (source,)):
            if marks.get(stream, 0) < baseline:
                raise HubError(409, "SNAPSHOT_DRIFT", "恢复快照缺失流或水位回退")
        for stream, mark in marks.items():
            ack, _, last = self.store.offset(source, stream)
            if self.hot is not None:
                incoming = pending["sequence_no"] if pending and pending["stream_id"] == stream else None
                lower = last if last and last <= at else second(self.hot.state["as_of"])
                self.store.record_gaps(source, stream, ack + 1, mark, lower, at, sid, incoming)
            self.store.advance(source, stream, max(ack, mark), mark, max(last, at))
        covered = dict(self.hot.covered) if self.hot else {}
        covered[source] = marks
        authority = Mirror(snapshot_state(view), covered=covered)
        db.execute("DELETE FROM frames WHERE kind='periodic' AND at>=?", (at,))
        mirror = fold_uncovered(self.store, authority, at)
        self.store.frame(at, mirror, "snapshot", self.stale_seconds, authority=authority)
        snapshot_anchors(self.store, mirror.state, at)
        return at, mirror

    def _snapshot_covering(self, pending, minimum):
        view = self.reader.snapshot()
        if view["event_watermarks"].get(pending["stream_id"], -1) < minimum:
            raise HubError(409, "SNAPSHOT_DRIFT", "快照水位没有覆盖待恢复区间")
        return view

    def _sync(self):
        view = self.reader.snapshot()
        self._refresh(view)
        return view

    def sync(self):
        with self.lock:
            return deepcopy(self._sync())

    def _check(self, route, body):
        if route not in SCHEMAS:
            raise HubError(404, "UNKNOWN_ROUTE", "未定义的接收端点")
        try:
            validate(SCHEMAS[route], body)
        except ValidationError as exc:
            raise HubError(422, "SCHEMA_INVALID", exc.message, exc.path) from exc
        if body["plant_namespace"] != self.plant:
            raise HubError(409, "SCOPE_MISMATCH", "事件与绑定厂区不一致")

    def _foreign_scope(self, source):
        return source.startswith(("simulation.", "plant.")) and source != self.plant

    def _check_source(self, body):
        source = body["source_id"]
        if self._foreign_scope(source) or (
                source != self.store.setting("source") and source not in self.source_ids):
            raise HubError(403, "SOURCE_FORBIDDEN", "事件来源未获该厂区绑定")

    def receive(self, route, body):
        self._check(route, body)
        with self.lock:
            if route == "register":
                if base_url(body["callback_base_url"]) != self.reader.url:
                    raise HubError(409, "SCOPE_MISMATCH", "注册地址与配置不一致")
                if self.plant.startswith("simulation.") and body["environment_mode"] == "production":
                    raise HubError(403, "SCOPE_MISMATCH", "仿真厂区不能注册为生产环境")
                if self.hot is None:
                    self._sync()
                with self.store.db:
                    self.store.db.execute("INSERT OR REPLACE INTO config VALUES('register',?)", (encode(body),))
                return dict(registered=True, plant_namespace=self.plant)
            if self.store.setting("register") is None:
                raise HubError(409, "UNREGISTERED", "请先注册厂区")
            self._check_source(body)
            return self._receive(route, body)

    def _recover(self, pending, acked):
        source, stream, number = (pending[k] for k in ("source_id", "stream_id", "sequence_no"))
        while acked + 1 < number:
            page = self.reader.page(source, stream, acked)
            if page is None:
                return self._snapshot_covering(pending, number - 1)
            previous = acked
            for entry in page:
                route, body = checked_record(self, entry, source, stream, acked)
                if body["sequence_no"] >= number:
                    break
                self._receive(route, body)
                acked = self.store.offset(source, stream)[0]
                if acked + 1 >= number:
                    break
            if acked == previous:
                raise HubError(503, "SEQUENCE_GAP", "补拉页未覆盖下一序号")

    def _receive(self, route, body):
        checksum = hashlib.sha256(encode(body)).hexdigest()
        duplicate = self.store.duplicate(route, body, checksum)
        if duplicate:
            return duplicate
        source, stream, number = (body[k] for k in ("source_id", "stream_id", "sequence_no"))
        acked = self.store.offset(source, stream)[0]
        gap, snapshot, expired = None, None, None
        if number > acked + 1:
            gap = dict(expected_sequence_no=acked + 1, observed_sequence_no=number)
            snapshot = self._recover(body, acked)
            expired = stream if snapshot else None
            if duplicate := self.store.duplicate(route, body, checksum):
                return duplicate
        if route == "ingest/domain-events" and number > self.store.offset(source, stream)[1]:
            if not snapshot or snapshot["event_watermarks"].get(stream, 0) < number:
                snapshot = self._snapshot_covering(body, number)
        if snapshot:
            return self._refresh(snapshot, (route, body), gap, expired)
        batch = Batch(self)
        with self.store.db:
            receipt = batch.append(route, body, gap=gap)
        self._commit(batch)
        return receipt

    def _refresh(self, view, incoming=None, gap=None, expired=None):
        batch = Batch(self)
        pending = incoming[1] if incoming else None
        source = pending["source_id"] if pending else view.get("source_id", self.plant)
        if source != view.get("source_id", self.plant):
            raise HubError(409, "SCOPE_MISMATCH", "恢复快照数据源不匹配")
        records = records_to_cut(self, view, incoming, expired) if self.hot else ()
        cut = second(view["as_of"])
        authority = Mirror(snapshot_state(view))
        with self.store.db:
            self.store.bind_snapshot(view)
            receipt = None
            for route, body in records:
                is_pending = pending and body["event_id"] == pending["event_id"]
                if is_pending and (route, body) != incoming:
                    raise HubError(409, "IDEMPOTENCY_CONFLICT", "补拉事件与已收事件内容不符")
                ack = batch.append(route, body, until=cut, gap=gap if is_pending else None, authoritative=authority)
                if is_pending:
                    receipt = ack
            at, mirror = self._snapshot(view, pending=pending, source=source)
            batch.head = max(at, batch.head if batch.head is not None else at)
            batch.mirror = reconstruct(self.store, batch.head) if batch.head > at else mirror
            if incoming and receipt is None:
                receipt = batch.append(*incoming, gap=gap)
            batch.notices.append(dict(snapshot_id=view["snapshot_id"]))
        self.gaps = self.store.gaps()
        self._commit(batch)
        return receipt

    def _commit(self, batch):
        self.count, self.head_at = batch.count, batch.head
        self.hot = batch.mirror
        self.published = self.hot, self.gaps
        for notice in batch.notices:
            self._notice(**notice)

    def _live(self):
        mirror, gaps = self.published
        if mirror is None:
            raise HubError(503, "NO_KEYFRAME", "尚未取得强一致基线")
        at = int(time())
        return mirror, dict(mode="live", at=timestamp(at), state=mirror.view(at, self.stale_seconds),
                            active_gaps=active(gaps, at))

    def live(self):
        return json.loads(self.live_bytes())

    def live_bytes(self):
        return self.encoder.response(*self._live())

    def timeline(self):
        with read_view(self.store.path) as history:
            return history.timeline()

    def replay(self, at):
        sec = second(at)
        with read_view(self.store.path) as history:
            _, end = history.extent()
            if end is not None and sec > end:
                raise HubError(404, "OUTSIDE_TIMELINE", "请求时刻超过已记录的时间轴")
            return replay(history, sec, self.stale_seconds)
