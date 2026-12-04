"""One plant per journal. Each event, receipt, frontier and derived frame commit together."""

import json
import hashlib
from pathlib import Path
import sqlite3
import zlib

from southbound_kit.mock_receiver.wire import digest, encode
from twin_hub.common import HubError, event_key
from .queries import Queries


SCHEMA = """
CREATE TABLE IF NOT EXISTS config(name TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS snapshots(id TEXT PRIMARY KEY,hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS snapshot_payloads(id TEXT PRIMARY KEY, raw BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS events(
 id TEXT PRIMARY KEY, source TEXT NOT NULL, stream TEXT NOT NULL, seq INTEGER NOT NULL,
 at INTEGER NOT NULL, occurred INTEGER NOT NULL, route TEXT NOT NULL, hash TEXT NOT NULL,
 raw BLOB NOT NULL, delta BLOB, receipt BLOB NOT NULL, UNIQUE(source,stream,seq));
CREATE INDEX IF NOT EXISTS chronology ON events(at,occurred,stream,seq,id) WHERE delta IS NOT NULL;
CREATE INDEX IF NOT EXISTS event_times ON events(at DESC);
CREATE TABLE IF NOT EXISTS offsets(source TEXT,stream TEXT,acked INTEGER,baseline INTEGER,
 at INTEGER, PRIMARY KEY(source,stream));
CREATE TABLE IF NOT EXISTS frames(at INTEGER, serial INTEGER, kind TEXT, snapshot_id TEXT,
 state_sha256 TEXT, payload BLOB, UNIQUE(at,serial,kind,snapshot_id));
CREATE INDEX IF NOT EXISTS cuts ON frames(at DESC);
CREATE TABLE IF NOT EXISTS data_gaps(source TEXT,stream TEXT,lo INTEGER,hi INTEGER,
 start INTEGER,end INTEGER,snapshot_id TEXT,PRIMARY KEY(source,stream,lo,hi));
CREATE TABLE IF NOT EXISTS anchors(id TEXT PRIMARY KEY,at INTEGER,kind TEXT,summary TEXT);
"""


class Store(Queries):
    def __init__(self, directory, plant, url):
        Path(directory).mkdir(parents=True, exist_ok=True)
        self.path = Path(directory) / "twin_journal.sqlite3"
        super().__init__(sqlite3.connect(self.path, check_same_thread=False))
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        try:
            with self.db:
                for key, value in (("plant", plant), ("adapter", url)):
                    self.db.execute("INSERT OR IGNORE INTO config VALUES(?,?)", (key, value))
                    if self.setting(key) != value:
                        raise HubError(409, "SCOPE_MISMATCH", "账本已绑定其他厂区或适配器")
        except BaseException:
            self.db.close()
            raise

    def setting(self, name):
        row = self.db.execute("SELECT value FROM config WHERE name=?", (name,)).fetchone()
        return row[0] if row else None

    def offset(self, source, stream):
        row = self.db.execute("SELECT acked,baseline,at FROM offsets WHERE source=? AND stream=?",
                              (source, stream)).fetchone()
        return row or (0, 0, 0)

    def advance(self, source, stream, acked, baseline, at):
        self.db.execute("INSERT OR REPLACE INTO offsets VALUES(?,?,?,?,?)", (source, stream, acked, baseline, at))

    def duplicate(self, route, body, checksum):
        row = self.db.execute("SELECT route,hash,receipt FROM events WHERE id=?", (body["event_id"],)).fetchone()
        if row and row[:2] == (route, checksum):
            return dict(json.loads(row[2]), replayed=True)
        if row or self.db.execute("SELECT 1 FROM events WHERE source=? AND stream=? AND seq=?",
                                  (body["source_id"], body["stream_id"], body["sequence_no"])).fetchone():
            raise HubError(409, "IDEMPOTENCY_CONFLICT", "事件编号或流内序号已被使用")
        return None

    def insert(self, route, body, payload, checksum, delta, receipt, at):
        occurred, stream, seq, eid = event_key(body)
        self.db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
            eid, body["source_id"], stream, seq, at, occurred, route, checksum, payload,
            encode(delta) if delta is not None else None, encode(receipt)))

    def bind_snapshot(self, view):
        payload = encode(view)
        sid, checksum = view["snapshot_id"], hashlib.sha256(payload).hexdigest()
        self.db.execute("INSERT OR IGNORE INTO snapshots VALUES(?,?)", (sid, checksum))
        if self.snapshot_digest(sid) != checksum:
            raise HubError(409, "IDEMPOTENCY_CONFLICT", "相同的快照编号对应不同内容")
        self.db.execute("INSERT OR IGNORE INTO snapshot_payloads VALUES(?,?)", (sid, zlib.compress(payload, 1)))

    def frozen_snapshot(self, snapshot_id):
        row = self.db.execute("SELECT raw FROM snapshot_payloads WHERE id=?", (snapshot_id,)).fetchone()
        return json.loads(zlib.decompress(row[0])) if row else None

    def snapshot_digest(self, snapshot_id):
        row = self.db.execute("SELECT hash FROM snapshots WHERE id=?", (snapshot_id,)).fetchone()
        return row[0] if row else None

    def frame(self, at, mirror, kind, stale_seconds, *, authority=None):
        rowid = self.db.execute("SELECT MAX(rowid) FROM events").fetchone()[0] or 0
        saved = authority if authority is not None else mirror
        fields = [saved.state, saved.clocks, stale_seconds, saved.covered, saved.last_key]
        # A partial cut needs its original base to interleave later arrivals.
        partial = authority is not None and authority is not mirror
        payload = encode({"authority": fields, "telemetry_order": 2} if partial else fields)
        sha = digest(mirror.view(at, stale_seconds))
        self.db.execute("INSERT OR REPLACE INTO frames VALUES(?,?,?,?,?,?)",
                        (at, rowid, kind, mirror.state["snapshot_id"], sha, zlib.compress(payload, 1)))

    def record_gaps(self, source, stream, lo, hi, start, end, snapshot_id, observed=None):
        if lo > hi:
            return
        known = {r[0] for r in self.db.execute("SELECT seq FROM events WHERE source=? AND stream=? AND seq BETWEEN ? AND ?",
                                              (source, stream, lo, hi))}
        if observed is not None and lo <= observed <= hi:
            known.add(observed)
        for seq in sorted(known) + [hi + 1]:
            if lo < seq:
                self.db.execute("INSERT INTO data_gaps VALUES(?,?,?,?,?,?,?)",
                                (source, stream, lo, seq - 1, start, end, snapshot_id))
            lo = seq + 1

    def anchor(self, eid, at, kind, summary):
        self.db.execute("INSERT OR IGNORE INTO anchors VALUES(?,?,?,?)", (eid, at, kind, str(summary)))
