"""Durable request bindings and native compensation evidence."""

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3

from iuos.domain import canonical_json
from . import events


class Conflict(Exception):
    def __init__(self, message, *, code="STALE_REVISION", **details):
        super().__init__(message)
        self.details = details
        self.code = "RECOVERY_REQUIRED" if "recovery_preview" in details or "recovery_receipt" in details else code


class Ledger:
    def __init__(self, path, namespace):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.scope = namespace
        self.owner = sqlite3.connect(self.path.with_suffix(".owner.sqlite3"), timeout=0, check_same_thread=False)
        try:
            self.owner.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            self.owner.close()
            raise RuntimeError("同一本地回执账本正由另一参考桥使用") from None
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            events.init(db)
            db.execute("""CREATE TABLE IF NOT EXISTS requests (
                plant TEXT, kind TEXT, key TEXT, digest TEXT, data TEXT,
                PRIMARY KEY(plant,kind,key))""")
            db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
                plant TEXT, receiver TEXT, topic TEXT, entity TEXT, value TEXT,
                PRIMARY KEY(plant,receiver,topic,entity))""")

    def close(self):
        self.owner.close()

    @contextmanager
    def db(self):
        conn = sqlite3.connect(self.path, timeout=30)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def load(self, kind, key, digest=None):
        with self.db() as db:
            row = db.execute("SELECT digest,data FROM requests WHERE plant=? AND kind=? AND key=?",
                             (self.scope, kind, key)).fetchone()
        if row and digest is not None and row[0] != digest:
            raise Conflict("相同幂等键的请求内容不同", code="IDEMPOTENCY_CONFLICT")
        return json.loads(row[1]) if row else None

    def begin(self, kind, key, digest, data):
        with self.db() as db:
            db.execute("INSERT INTO requests VALUES (?,?,?,?,?)", (self.scope, kind, key, digest, canonical_json(data)))

    def update(self, kind, key, data):
        with self.db() as db:
            db.execute("UPDATE requests SET data=? WHERE plant=? AND kind=? AND key=?",
                       (canonical_json(data), self.scope, kind, key))

    def unresolved(self):
        with self.db() as db:
            rows = db.execute("""SELECT key FROM requests WHERE plant=? AND kind='commit'
                                 AND json_extract(data,'$.phase')='preparing' ORDER BY key""", (self.scope,))
            return [row[0] for row in rows]

    def last(self, receiver, topic, entity):
        with self.db() as db:
            row = db.execute("SELECT value FROM deliveries WHERE plant=? AND receiver=? AND topic=? AND entity=?",
                             (self.scope, receiver, topic, entity)).fetchone()
            return row[0] if row else None

    def delivered(self, receiver, topic, entity, value):
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO deliveries VALUES (?,?,?,?,?)",
                       (self.scope, receiver, topic, entity, value))
