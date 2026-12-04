"""Independent test adapter with restartable SQLite transactions and a reversible test fixture."""

from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import RLock
from urllib.request import Request, urlopen
from uuid import uuid4

from southbound_kit.mock_receiver.validation import ValidationError, validate

from .model import AutomotiveEmitter, fingerprint


def error(code, **details):
    return {"error": dict(code=code, message=code, field_path="$", retryable=False, details=details)}


class Peer(AutomotiveEmitter):
    def __init__(self, fault=None, *, legacy=True, seed=0, scenario="normal_shift", units=2, mode="validation"):
        super().__init__(seed, scenario, units, legacy=legacy)
        self.push["register"]["environment_mode"] = mode
        self.fault, self.lock, self.write_count = fault, RLock(), 0
        self.original = deepcopy(self.state)
        self.temp = TemporaryDirectory(prefix="emitter-")
        self.path = Path(self.temp.name) / "adapter.db"
        self.trigger = self.marker = None
        self.db = self.connect()
        self.db.executescript("CREATE TABLE actions(k TEXT PRIMARY KEY,d TEXT,r TEXT,b TEXT);"
                              "CREATE TABLE business(v TEXT)")
        self.db.execute("INSERT INTO business VALUES(?)", (json.dumps(self.state),))
        self.db.commit()

    def connect(self):
        return sqlite3.connect(self.path, check_same_thread=False)

    def close(self):
        self.db.close()
        self.temp.cleanup()

    def save(self):
        self.db.execute("UPDATE business SET v=?", (json.dumps(self.state),))

    def send(self, base):
        packets = [("register", dict(self.push["register"], callback_base_url=self.url))]
        packets += [(r["route"], r["body"]) for r in self.transmission()]
        for route, body in packets:
            if self.fault == "missing_event" and route == "ingest/station-events":
                continue
            req = Request(base + "/api/southbound/v1/" + route, json.dumps(body).encode(),
                          {"Content-Type":"application/json"})
            with urlopen(req, timeout=8) as res:
                if res.status != 200:
                    raise ValueError(res.status)
        return 200, {}

    def route(self, name, body):
        reg = self.push["register"]
        if name == "health":
            h = {k:reg[k] for k in ("environment_mode","declared_capabilities","plant_namespace",
                                     "protocol_version","schema_version")}
            h["data_origin"] = "synthetic"
            h["domains"] = {k:dict(ready=True) for k in ("order","process","inventory","schedule",
                                                         "execution","telemetry","control")}
            return 200, h
        if name == "push-once":
            return self.send(body["receiver_url"])
        if name == "snapshot":
            before = dict(self.state["revisions"])
            if self.trigger == "snapshot_drift":
                self.state["orders"][0]["tardiness_weight"] += 1
                self.state["revisions"]["order:ORDER-A"] = fingerprint(self.state["orders"][0])
                self.marker["observed"], self.trigger = True, None
            if before != self.state["revisions"]:
                return 409, error("SNAPSHOT_DRIFT")
            view = deepcopy(self.state)
            if self.fault == "clock":
                view["plant"]["shift_start"] = "2026-01-01T08:00:00"
            if self.fault == "link":
                view["units"][0]["route"] = ["missing"]
            return 200, view
        if name == "revisions":
            validate("revisions_request",body)
            return 200, {"revisions": {} if self.fault == "tokens" else self.state["revisions"]}
        if name == "events":
            stream = body.get("stream_id")
            cursor = body.get("after_sequence_no")
            if not stream or not str(cursor).isdecimal():
                return 422,error("SCHEMA_INVALID")
            if body.get("source_id",self.state["plant_namespace"]) != self.state["plant_namespace"]:
                return 422,error("SCHEMA_INVALID")
            return 200, {"events":[r for r in self.history if r["body"]["stream_id"] == stream
                                   and r["body"]["sequence_no"] > int(cursor)][:100]}
        if name in ("commits","compensations"):
            validate("commit" if name=="commits" else "compensation",body)
            with self.db:
                return self.transaction(name,body)
        return 404, error("UNSUPPORTED_CAPABILITY")

    def transaction(self, name, body):
        key, d = name + "/" + body["idempotency_key"], fingerprint(body)
        entry = self.db.execute("SELECT d,r FROM actions WHERE k=?", (key,)).fetchone()
        if entry:
            if d != entry[0]:
                return 409, error("IDEMPOTENCY_CONFLICT")
            return 200, {**json.loads(entry[1]), "replayed":True}
        before = deepcopy(self.state)
        status, reply = self.commit(body) if name == "commits" else self.reverse(body)
        if status == 200:
            self.db.execute("INSERT INTO actions VALUES (?,?,?,?)",(key,d,json.dumps(reply),json.dumps(before)))
        self.save()
        return status, reply

    def commit(self, body):
        target = body["target"]
        field = {"schedule":"schedules","execution":"executions"}.get(target)
        if not field:
            return 422, error("UNSUPPORTED_CAPABILITY")
        expected = body["expected_revisions"]
        if not expected.items() <= self.state["revisions"].items():
            if self.fault == "stale_accepted":
                row = self.db.execute("SELECT r FROM actions WHERE k LIKE 'commits/%'").fetchone()
                if row:
                    return 200, {**json.loads(row[0]),"replayed":True}
            if self.fault == "stale_side_effect" and self.state[field]:
                self.state[field][0]["quantity"] += 1
            return 409, error("STALE_REVISION")
        if self.state["consistency"] != "revision_checked" or body["snapshot_id"] != self.state["snapshot_id"]:
            return 409,error("STALE_REVISION")
        template = self.state["conformance"].get(target)
        if not template:
            return 403,error("UNSUPPORTED_CAPABILITY")
        rows = body["payload"]["allocations" if target=="schedule" else "executions"]
        if (len(rows) != 1 or rows[0]["order_id"] != template["order_id"] or
                set(expected) != {target+":"+template["order_id"]}):
            return 403,error("UNSUPPORTED_CAPABILITY")
        before = deepcopy(self.state)
        ident = "allocation_id" if target=="schedule" else "execution_id"
        self.state[field] = [r for r in self.state[field] if r[ident]!=rows[0][ident]] + deepcopy(rows)
        after = {k:fingerprint((body["idempotency_key"],rows)) for k in expected}
        self.state["revisions"].update(after)
        self.state["snapshot_id"] = fingerprint(self.state["revisions"])
        readback = deepcopy([r for r in self.state[field] if r[ident]==rows[0][ident]])
        if self.trigger == "readback_mismatch":
            readback.clear()
            self.marker["observed"] = True
        if readback != rows:
            self.state = before
            return 409, error("READBACK_MISMATCH")
        self.write_count += 1
        if self.fault == "read_back":
            self.state[field][0]["quantity"] += 1
        return 200, dict(receipt_id=body["idempotency_key"], target=target, compensation_token=uuid4().hex,
                         before_revisions=expected, after_revisions=after, replayed=False)

    def reverse(self, body):
        receipt=body["receipt"]
        row=self.db.execute("SELECT r,b FROM actions WHERE k=?",("commits/"+receipt["receipt_id"],)).fetchone()
        if not row or dict(receipt,replayed=False) != json.loads(row[0]):
            return 403, error("RECOVERY_REQUIRED")
        current = {k:self.state["revisions"][k] for k in receipt["after_revisions"]}
        field = {"schedule":"schedules","execution":"executions"}[receipt["target"]]
        preview = dict(versions=current, current=deepcopy(self.state[field]))
        if current != receipt["after_revisions"] and body.get("reviewed") != preview:
            return 409, error("RECOVERY_REQUIRED", recovery_preview=preview)
        if self.fault != "rollback":
            old = json.loads(row[1])
            self.state[field] = old[field]
            self.state["revisions"].update(receipt["before_revisions"])
            self.state["snapshot_id"] = (self.original["snapshot_id"] if self.state["revisions"] ==
                                         self.original["revisions"] else fingerprint(self.state["revisions"]))
        return 200, dict(receipt_id=receipt["receipt_id"],target=receipt["target"],restored=True,replayed=False,
                         after_revisions=receipt["before_revisions"])

    @contextmanager
    def witness(self, kind, context):
        marker = {"observed":False}
        with self.lock:
            self.trigger, self.marker = kind, marker
            if kind == "snapshot_drift":
                old = deepcopy(self.state)
            elif kind == "external_edit":
                receipt = context["receipt"]
                self.state["schedules"][0]["quantity"] += 1
                self.state["revisions"].update({k:fingerprint(self.state["schedules"]) for k in receipt["after_revisions"]})
                expected = dict(versions={k:self.state["revisions"][k] for k in receipt["after_revisions"]},
                                current=deepcopy(self.state["schedules"]))
                marker["approve"] = lambda preview: preview == expected
                marker["observed"] = True
            elif kind == "restart":
                self.db.close()
                self.db = self.connect()
                self.state = json.loads(self.db.execute("SELECT v FROM business").fetchone()[0])
                marker["observed"] = True
        try:
            yield marker
        finally:
            with self.lock:
                if kind == "snapshot_drift":
                    self.state = old
                self.trigger = self.marker = None

