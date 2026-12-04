"""Append immutable observations and the matching snapshot frontier in one transaction."""

from collections import defaultdict
from datetime import datetime
import json

from iuos.domain import canonical_json, sha256_hex


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS positions (
        plant TEXT, unit TEXT, payload TEXT, revision INTEGER, PRIMARY KEY(plant,unit))""")
    db.execute("""CREATE TABLE IF NOT EXISTS events (
        plant TEXT, stream TEXT, seq INTEGER, event_id TEXT, route TEXT, document TEXT,
        PRIMARY KEY (plant,stream,seq), UNIQUE(plant,event_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS observed (
        plant TEXT, stream TEXT, entity TEXT, digest TEXT, PRIMARY KEY(plant,stream,entity))""")
    db.execute("""CREATE INDEX IF NOT EXISTS event_origin ON events(
        plant, json_extract(document,'$.source_event_id'),seq) WHERE stream='mes'""")
    db.execute("""CREATE INDEX IF NOT EXISTS telemetry_resource ON events(
        plant, json_extract(document,'$.samples[0].resource_id'),seq) WHERE stream='telemetry'""")


def _station_events(view):
    plant = view["plant"]["plant_namespace"]
    yield from view.get("buffer_events", ())
    for row in view["executions"]:
        candidates = [u["unit_id"] for u in view["units"] if u["order_id"] == row["order_id"] and u["unit_kind"] == "primary"]
        unit = row.get("unit_id") or (candidates[0] if len(candidates) == 1 else None)
        if not row.get("resource_id") or not unit:
            continue
        for kind, field in (("operation_start", "actual_starts_at"), ("operation_complete", "actual_ends_at")):
            if at := row.get(field):
                yield dict(plant_namespace=plant, event_id=sha256_hex([plant, row["execution_id"], kind, at]),
                           occurred_at=at, kind=kind, order_id=row["order_id"], operation_id=row["operation_id"],
                           unit_id=unit, resource_id=row["resource_id"],
                           **{k: row[k] for k in ("operation_instance_id", "visit_index", "route_version") if k in row},
                           completed_quantity=row["completed_quantity"] if kind == "operation_complete" else 0)


def observations(view, now):
    plant = view["plant"]["plant_namespace"]
    for event in sorted(_station_events(view), key=lambda row: (datetime.fromisoformat(row["occurred_at"]), row["event_id"])):
        yield "mes", "ingest/station-events", event["event_id"], sha256_hex(event), event
    for row in sorted(view["telemetry"], key=lambda row: (row["observed_at"], row["resource_id"])):
        event = dict(plant_namespace=plant, occurred_at=row["observed_at"], samples=[row])
        yield "telemetry", "ingest/telemetry", row["resource_id"], sha256_hex(row), event
    for key, token in sorted(view["revisions"].items()):
        domain, entity = key.split(":", 1)
        if domain == "planning":
            domain = "process"
        if domain in ("order", "inventory", "process", "schedule", "execution", "control"):
            event = dict(plant_namespace=plant, occurred_at=now, domain=domain, entity_ids=[entity],
                         summary=f"{key} revision {token}")
            yield domain, "ingest/domain-events", key, token, event


def _timestamp_only(db, plant, sample):
    """Plane B reads observe the newest timestamp. Only the Plane A publisher emits unchanged heartbeats."""
    row = db.execute("""SELECT document FROM events WHERE plant=? AND stream='telemetry'
        AND json_extract(document,'$.samples[0].resource_id')=? ORDER BY seq DESC LIMIT 1""",
                     (plant, sample["resource_id"])).fetchone()
    if row is None:
        return False
    previous = json.loads(row[0])["samples"][0]
    # A regressing device clock is itself a change. Native timestamps are normalized to UTC.
    return (previous["observed_at"] < sample["observed_at"] and
            {**previous, "observed_at": sample["observed_at"]} == sample)


def capture(ledger, view, now, publish_samples=False):
    plant = ledger.scope
    with ledger.db() as db:
        db.execute("BEGIN IMMEDIATE")
        for unit in view["units"]:
            key = plant, unit["unit_id"]
            pos = canonical_json(unit["current_position"])
            prior = db.execute("SELECT payload,revision FROM positions WHERE plant=? AND unit=?", key).fetchone()
            rev = (prior[1] + int(prior[0] != pos)) if prior else int(unit["current_position"] is not None)
            unit["position_revision"] = rev
            db.execute("INSERT OR REPLACE INTO positions VALUES (?,?,?,?)", (*key, pos, rev))
        heads = defaultdict(int, db.execute("SELECT stream,MAX(seq) FROM events WHERE plant=? GROUP BY stream",
                                             (plant,)).fetchall())
        for stream, route, entity, digest, body in observations(view, now):
            key = (plant, stream, entity)
            old = db.execute("SELECT digest FROM observed WHERE plant=? AND stream=? AND entity=?", key).fetchone()
            if old == (digest,):
                continue
            if stream == "telemetry" and not publish_samples and _timestamp_only(db, plant, body["samples"][0]):
                continue
            seq = heads[stream] + 1
            eid = sha256_hex([plant, stream, entity, digest, seq])
            event = dict(body, event_id=eid, source_id=plant, stream_id=stream, sequence_no=seq,
                         protocol_version="1.0", schema_version="1.0")
            if "event_id" in body:
                event["source_event_id"] = body["event_id"]
            db.execute("INSERT INTO events VALUES (?,?,?,?,?,?)", (plant, stream, seq, eid, route, canonical_json(event)))
            db.execute("INSERT OR REPLACE INTO observed VALUES (?,?,?,?)", (*key, digest))
            heads[stream] = seq
        if view.get("buffer_events"):
            view["buffer_events"] = [_envelope(db, plant, e["event_id"]) for e in view["buffer_events"]]
        return dict(heads)


def _envelope(db, plant, origin):
    row = db.execute("""SELECT document FROM events WHERE plant=? AND stream='mes'
                        AND json_extract(document,'$.source_event_id')=? ORDER BY seq DESC LIMIT 1""",
                     (plant, origin)).fetchone()
    return json.loads(row[0])


def page(ledger, stream, after, limit=100):
    if not stream or type(after) is not int or after < 0:
        raise ValueError("stream_id and nonnegative after_sequence_no required")
    with ledger.db() as db:
        rows = db.execute("""SELECT route,document FROM events WHERE plant=? AND stream=? AND seq>?
                             ORDER BY seq LIMIT ?""", (ledger.scope, stream, after, limit)).fetchall()
    return [{"route": route, "body": json.loads(doc)} for route, doc in rows]
