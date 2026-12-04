"""One sealed state row in the approval DB. No independent whole-store rollback claim."""

from contextlib import closing
import ctypes
import json
import os
from pathlib import Path
import secrets
import sqlite3


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _dpapi(data, protect):
    if os.name != "nt":
        raise RuntimeError("An explicit protected Ring-0 state key is required on this platform")
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    func = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    memory = ctypes.create_string_buffer(data)
    source = _Blob(len(data), ctypes.addressof(memory))
    result = _Blob()
    if not func(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


def _key(db_path, configured, initialize):
    if configured is not None:
        if not isinstance(configured, bytes) or len(configured) != 32:
            raise ValueError("Ring-0 state key must be 32 bytes")
        return configured
    path = db_path.with_suffix(".ring0.dpapi")
    if initialize:
        data = _dpapi(secrets.token_bytes(32), True)
        with path.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    return _dpapi(path.read_bytes(), False)


def _check_history(connection, path):
    main, = [r[2] for r in connection.execute("PRAGMA database_list") if r[1] == "main"]
    level, = connection.execute("PRAGMA synchronous").fetchone()
    mode, = connection.execute("PRAGMA journal_mode").fetchone()
    if (not connection.in_transaction or level < 2 or mode in ("off", "memory")
            or not main or not path.samefile(main)):
        raise RuntimeError("Ring-0 requires the owner's durable approval transaction")


def _check_head(connection, body):
    last = connection.execute("SELECT seq,audit_json FROM approval_events ORDER BY seq DESC LIMIT 1").fetchone()
    head = (last[0], json.loads(last[1])["entry_hash"]) if last else (0, "")
    count, = connection.execute("SELECT COUNT(*) FROM approval_events").fetchone()
    if count != body["seq"] or (body["seq"], body["head"]) != head:
        raise ValueError("Ring-0 audit head differs from approval history")


class StateStore:
    def __init__(self, path):
        self.path = Path(path).resolve(strict=True)
        self.previous = None
        self.audit_connection = None

    def bootstrap(self, native, key, initialize):
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("PRAGMA synchronous=FULL")
            c.execute("BEGIN IMMEDIATE")
            if initialize:
                c.execute("CREATE TABLE ring0_state(id INTEGER PRIMARY KEY CHECK(id=1), envelope TEXT NOT NULL)")
                state = None
            else:
                (row_id, self.previous), = c.execute("SELECT id,envelope FROM ring0_state")
                state = json.loads(self.previous)
                if row_id != 1 or not isinstance(state, dict):
                    raise ValueError("Incompatible Ring-0 state")
            seal = native("state.bind", key=list(_key(self.path, key, initialize)), state=state)
            self.commit(c, seal)
            native("state.ack", mac=seal["mac"])

    def commit(self, c, seal):
        _check_history(c, self.path)
        _check_head(c, seal["body"])
        text = json.dumps(seal, sort_keys=True, separators=(",", ":"))
        if self.previous is None:
            c.execute("INSERT INTO ring0_state VALUES (1,?)", (text,))
        else:
            update = c.execute("UPDATE ring0_state SET envelope=? WHERE id=1 AND envelope=?", (text, self.previous))
            if update.rowcount != 1:
                raise RuntimeError("Ring-0 state changed outside the owner")
        c.commit()
        self.previous = text

    def save(self, seal):
        if self.audit_connection is not None:
            self.commit(self.audit_connection, seal)
            return
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("PRAGMA synchronous=FULL")
            c.execute("BEGIN IMMEDIATE")
            self.commit(c, seal)
