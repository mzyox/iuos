"""Durable Plane A receipts, contiguous stream offsets and telemetry projection."""

from datetime import UTC, datetime
from pathlib import Path
import sqlite3
from threading import RLock
from uuid import uuid4

from .errors import error
from .wire import decode, digest, encode


SCHEMA = """
CREATE TABLE IF NOT EXISTS registrations(plant TEXT PRIMARY KEY, body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS events(
 event_id TEXT PRIMARY KEY, hash TEXT NOT NULL, plant TEXT NOT NULL, source TEXT NOT NULL,
 stream TEXT NOT NULL, sequence INTEGER NOT NULL, instant TEXT NOT NULL, route TEXT NOT NULL,
 body BLOB NOT NULL, receipt BLOB NOT NULL, UNIQUE(plant,source,stream,sequence));
CREATE INDEX IF NOT EXISTS event_order ON events(instant,stream,sequence,event_id);
CREATE TABLE IF NOT EXISTS offsets(plant TEXT,source TEXT,stream TEXT,acked INTEGER,baseline INTEGER,
 PRIMARY KEY(plant,source,stream));
CREATE TABLE IF NOT EXISTS gaps(plant TEXT,source TEXT,stream TEXT,expected INTEGER,observed INTEGER,
 resolution TEXT DEFAULT 'open', snapshot_id TEXT, PRIMARY KEY(plant,source,stream,expected,observed));
CREATE TABLE IF NOT EXISTS devices(plant TEXT,resource TEXT,body BLOB, PRIMARY KEY(plant,resource));
CREATE TABLE IF NOT EXISTS baselines(plant TEXT,source TEXT,snapshot_id TEXT,body BLOB,
 PRIMARY KEY(plant,source,snapshot_id));
CREATE TABLE IF NOT EXISTS snapshot_skips(plant TEXT,source TEXT,stream TEXT,first INTEGER,last INTEGER,
 snapshot_id TEXT, PRIMARY KEY(plant,source,stream,first,last,snapshot_id));
"""
STREAM = "plant=? AND source=? AND stream=?"
ORDER = "instant,stream,sequence,event_id"


def instant(value):
    return datetime.fromisoformat(value).astimezone(UTC).isoformat(timespec="seconds")


def receipt_time():
    return datetime.now(UTC).isoformat(timespec="seconds")


class Journal:
    def __init__(self, path):
        self.lock = RLock()
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def close(self):
        with self.lock:
            self.db.close()

    def register(self, body):
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO registrations VALUES(?,?)",
                            (body["plant_namespace"], encode(body)))

    def registrations(self):
        with self.lock:
            return {plant: decode(body) for plant, body in self.db.execute("SELECT * FROM registrations")}

    def offset(self, key):
        with self.lock:
            row = self.db.execute("SELECT acked,baseline FROM offsets WHERE " + STREAM, key).fetchone()
            return row if row else (0, 0)

    def _advance(self, key, acked, baseline, snapshot_id=None):
        rows = self.db.execute("SELECT sequence FROM events WHERE " + STREAM +
                               " AND sequence>? ORDER BY sequence", (*key, acked))
        for (number,) in rows:
            if number != acked + 1:
                break
            acked = number
        self.db.execute("INSERT OR REPLACE INTO offsets VALUES(?,?,?,?,?)", (*key, acked, baseline))
        self.db.execute("UPDATE gaps SET resolution=?,snapshot_id=? WHERE " + STREAM +
                        " AND resolution='open' AND observed<=?",
                        ("snapshot" if snapshot_id else "replayed", snapshot_id, *key, acked))
        return acked

    def _project(self, key, event, sample):
        plant, source, stream = key
        order = (instant(event["occurred_at"]), stream, event["sequence_no"], event["event_id"])
        resource = sample["resource_id"]
        saved = self.db.execute("SELECT body FROM devices WHERE plant=? AND resource=?", (plant, resource)).fetchone()
        if saved:
            old = decode(saved[0])
            old_order = (old["occurred_at"], old["stream_id"], old["sequence_no"], old["event_id"])
            if (instant(sample["observed_at"]), order) < (instant(old["sample"]["observed_at"]), old_order):
                return False
        current = {"plant_namespace": plant, "source_id": source, "resource_id": resource, "stream_id": stream,
                   "occurred_at": order[0], "event_id": event["event_id"], "sequence_no": event["sequence_no"],
                   "sample": sample}
        self.db.execute("INSERT OR REPLACE INTO devices VALUES(?,?,?)", (plant, resource, encode(current)))
        return True

    def append(self, route, body):
        key = body["plant_namespace"], body["source_id"], body["stream_id"]
        number, event_id = body["sequence_no"], body["event_id"]
        checksum = digest(body)
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            old = self.db.execute("SELECT route,hash,receipt FROM events WHERE event_id=?", (event_id,)).fetchone()
            if old:
                if old[:2] != (route, checksum):
                    return 409, error("IDEMPOTENCY_CONFLICT", "该事件编号已对应另一载荷或端点", "$.event_id")
                return 200, {**decode(old[2]), "replayed": True}
            conflict = self.db.execute("SELECT event_id FROM events WHERE " + STREAM +
                                       " AND sequence=?", (*key, number)).fetchone()
            if conflict:
                return 409, error("IDEMPOTENCY_CONFLICT", "流内序号已分配给另一事件", "$.sequence_no")
            acked, baseline = self.offset(key)
            receipt = {"receipt_id": str(uuid4()), "event_id": event_id, "received_at": receipt_time(),
                       "replayed": False, "late_ignored": False}
            if number > acked + 1:
                self.db.execute("INSERT INTO gaps(plant,source,stream,expected,observed) VALUES(?,?,?,?,?)",
                                (*key, acked + 1, number))
                receipt["sequence_gap"] = {"expected_sequence_no": acked + 1, "observed_sequence_no": number}
            if route == "ingest/telemetry":
                ignored = [s["resource_id"] for s in body["samples"]
                           if number <= baseline or not self._project(key, body, s)]
                receipt.update(accepted=len(body["samples"]), late_ignored=bool(ignored), late_resource_ids=ignored)
            self.db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (event_id, checksum, *key, number, instant(body["occurred_at"]), route, encode(body), b""))
            receipt["acked_sequence_no"] = self._advance(key, acked, baseline)
            self.db.execute("UPDATE events SET receipt=? WHERE event_id=?", (encode(receipt), event_id))
            return 200, receipt

    def history(self, limit=None):
        query = "SELECT route,body,receipt FROM events ORDER BY " + ORDER
        with self.lock:
            if limit is not None:
                where = "SELECT event_id FROM events ORDER BY " + ORDER.replace(",", " DESC,") + " DESC LIMIT ?"
                query = "SELECT route,body,receipt FROM events WHERE event_id IN (" + where + ") ORDER BY " + ORDER
            rows = self.db.execute(query, () if limit is None else (limit,))
            return [{"route": route, "body": decode(body), **decode(receipt)} for route, body, receipt in rows]

    def overview(self):
        with self.lock:
            watermarks = [dict(zip(("plant_namespace", "source_id", "stream_id", "acked_sequence_no"), row))
                          for row in self.db.execute("SELECT plant,source,stream,acked FROM offsets ORDER BY 1,2,3")]
            fields = ("plant_namespace", "source_id", "stream_id", "expected_sequence_no",
                      "observed_sequence_no", "resolution", "snapshot_id")
            gaps = [dict(zip(fields, row)) for row in self.db.execute("SELECT * FROM gaps ORDER BY rowid DESC LIMIT 200")]
            devices = [decode(row[0]) for row in self.db.execute("SELECT body FROM devices ORDER BY plant,resource")]
            columns = ("plant_namespace", "source_id", "stream_id", "from_sequence_no", "through_sequence_no",
                       "snapshot_id")
            skips = [dict(zip(columns, row)) for row in self.db.execute(
                "SELECT * FROM snapshot_skips ORDER BY rowid DESC LIMIT 200")]
            return {"stream_watermarks": watermarks, "sequence_gaps": gaps, "device_states": devices,
                    "snapshot_skips": skips}

    def open_until(self, key):
        with self.lock:
            row = self.db.execute("SELECT MAX(observed) FROM gaps WHERE resolution='open' AND " + STREAM, key)
            return row.fetchone()[0]

    def rebase(self, key, snapshot):
        plant, source, stream = key
        watermark = snapshot["event_watermarks"].get(stream)
        if snapshot["plant_namespace"] != plant or snapshot["consistency"] != "revision_checked":
            raise ValueError("缺口恢复需要同一厂区的强一致快照")
        if type(watermark) is not int or watermark < 0:
            raise ValueError("快照缺少目标流的有效水位")
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            required = self.open_until(key)
            acked, _ = self.offset(key)
            if required is None:
                return acked
            if watermark < required - 1:
                raise ValueError("快照水位未覆盖缺口")
            if snapshot.get("source_id", source) != source:
                raise ValueError("快照数据源与补拉目标不一致")
            sid = snapshot["snapshot_id"]
            previous = self.db.execute("SELECT body FROM baselines WHERE plant=? AND source=? AND snapshot_id=?",
                                       (plant, source, sid)).fetchone()
            data = encode(snapshot)
            if previous and previous[0] != data:
                raise ValueError("相同快照编号对应不同内容")
            self.db.execute("INSERT OR IGNORE INTO baselines VALUES(?,?,?,?)", (plant, source, sid, data))
            self._apply_baseline(key, snapshot)
            for name, mark in snapshot["event_watermarks"].items():
                scope = (plant, source, name)
                old, baseline = self.offset(scope)
                if type(mark) is not int or mark < baseline:
                    raise ValueError("快照水位无效或早于已应用的基线")
                self._record_skips(scope, old, mark, sid)
                self._advance(scope, max(old, mark), mark, sid)
            return self.offset(key)[0]

    def _record_skips(self, key, old, mark, sid):
        next_no = old + 1
        existing = self.db.execute("SELECT sequence FROM events WHERE " + STREAM +
                                   " AND sequence BETWEEN ? AND ? ORDER BY sequence", (*key, next_no, mark))
        for (n,) in existing:
            if n > next_no:
                self.db.execute("INSERT INTO snapshot_skips VALUES(?,?,?,?,?,?)", (*key, next_no, n-1, sid))
            next_no = n + 1
        if next_no <= mark:
            self.db.execute("INSERT INTO snapshot_skips VALUES(?,?,?,?,?,?)", (*key, next_no, mark, sid))

    def _apply_baseline(self, key, snapshot):
        plant, source, stream = key
        marks = snapshot["event_watermarks"]
        protected = {}
        replaced = {}
        rows = self.db.execute("SELECT resource,body FROM devices WHERE plant=?", (plant,)).fetchall()
        for resource, raw in rows:
            old = decode(raw)
            if old["source_id"] != source or old["sequence_no"] > marks.get(old["stream_id"], -1):
                protected[resource] = old
            else:
                replaced[resource] = old["stream_id"]
                self.db.execute("DELETE FROM devices WHERE plant=? AND resource=?", (plant, resource))
        for sample in snapshot["telemetry"]:
            resource = sample["resource_id"]
            old = protected.get(resource)
            if old and (old["source_id"] != source or
                        instant(old["sample"]["observed_at"]) >= instant(sample["observed_at"])):
                continue
            name = replaced.get(resource, stream)
            event = {"occurred_at": sample["observed_at"], "event_id": snapshot["snapshot_id"],
                     "sequence_no": marks[name]}
            self._project((plant, source, name), event, sample)
