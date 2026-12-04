"""Versioned integrity records in the Saga database. A local head cannot detect a whole-file rollback."""

from collections import defaultdict
import json

from iuos.domain import SagaStatus, SagaStepRecord, SagaTransaction, WriteReceipt, canonical_json, sha256_hex


ZERO = "0"*64
TERMINAL = {SagaStatus.COMMITTED, SagaStatus.ROLLED_BACK}


def decode(tx_id, encoded):
    data = json.loads(encoded)
    steps = []
    for row in data["steps"]:
        receipt = row.pop("receipt")
        row["status"] = SagaStatus(row["status"])
        steps.append(SagaStepRecord(**row, receipt=WriteReceipt(**receipt) if receipt is not None else None))
    tx = SagaTransaction(**{**data, "status": SagaStatus(data["status"]), "steps": tuple(steps)})
    if tx.tx_id != tx_id or len({s.step_id for s in steps}) != len(steps) or encoded != canonical_json(tx):
        raise ValueError("Invalid Saga transaction identity or encoding")
    return tx


def initialize(db):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    journal, head, states = "saga_journal", "saga_head", "saga_transactions"
    marker = db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='saga_intents_v1'").fetchone()
    if marker or tables & {journal, head}:
        if not marker or not {journal, head, states} <= tables:
            raise ValueError("Incomplete Saga storage")
        return
    db.execute("""CREATE TABLE IF NOT EXISTS saga_transactions (
                   tx_id TEXT PRIMARY KEY, resource_ids TEXT NOT NULL, transaction_json TEXT NOT NULL)""")
    db.execute("""CREATE TABLE saga_journal (
                   seq INTEGER PRIMARY KEY, tx_id TEXT NOT NULL, event_json TEXT NOT NULL,
                   state_digest TEXT NOT NULL, prev_hash TEXT NOT NULL, entry_hash TEXT NOT NULL)""")
    db.execute("CREATE INDEX saga_intents_v1 ON saga_transactions(tx_id)")
    db.execute("""CREATE TABLE saga_head (
                   version INTEGER PRIMARY KEY CHECK(version=1), seq INTEGER NOT NULL, entry_hash TEXT NOT NULL)""")
    db.execute("INSERT INTO saga_head VALUES(1,0,?)", (ZERO,))
    for tid, resources, encoded in db.execute("SELECT * FROM saga_transactions ORDER BY tx_id"):
        decode(tid, encoded)
        append(db, tid, resources, encoded, dict(kind="legacy"))


def append(db, tid, resources, encoded, event):
    head = db.execute("SELECT seq,entry_hash FROM saga_head WHERE version=1").fetchone()
    if head is None:
        raise ValueError("Missing Saga journal head")
    number, previous = head
    row = (number+1, tid, canonical_json(event), sha256_hex([resources, encoded]), previous)
    digest = sha256_hex(row)
    db.execute("INSERT INTO saga_journal VALUES(?,?,?,?,?,?)", (*row, digest))
    changed = db.execute("UPDATE saga_head SET seq=?,entry_hash=? WHERE version=1 AND seq=? AND entry_hash=?",
                         (number+1, digest, number, previous))
    if changed.rowcount != 1:
        raise ValueError("Saga journal head changed")


def inspect(db):
    """Check the global sequence and the materialized state at one SQLite snapshot."""
    latest, history, keys = {}, defaultdict(dict), {}
    n, previous = 0, ZERO
    for seq, tid, encoded, state, parent, digest in db.execute("SELECT * FROM saga_journal ORDER BY seq"):
        if seq != n+1 or previous != parent or digest != sha256_hex((seq, tid, encoded, state, parent)):
            raise ValueError("Broken Saga journal chain")
        n, previous = seq, digest
        latest[tid] = state
        event = json.loads(encoded)
        if event["kind"] in ("intent", "outcome"):
            track_event(history[tid], keys, tid, event)
    if db.execute("SELECT seq,entry_hash FROM saga_head WHERE version=1").fetchone() != (n, previous):
        raise ValueError("Saga journal truncated or head changed")
    states = {}
    for tid, resources, encoded in db.execute("SELECT * FROM saga_transactions ORDER BY tx_id"):
        if latest.pop(tid, None) != sha256_hex([resources, encoded]):
            raise ValueError("Saga state does not match journal")
        ids = json.loads(resources)
        if not isinstance(ids, list) or any(not isinstance(k, str) or not k for k in ids):
            raise ValueError("Invalid Saga resource list")
        states[tid] = decode(tid, encoded), tuple(ids)
    if latest:
        raise ValueError("Missing Saga state")
    return states, history, keys


def track_event(steps, keys, tid, event):
    step = event["step_id"]
    last = steps.get(step)
    if event["kind"] == "intent":
        payload = event["payload_digest"]
        key = event["idempotency_key"]
        identity_fields = {k: v for k, v in event.items() if k != "intent_digest"}
        if (not key or event["tx_id"] != tid or event["intent_digest"] != sha256_hex(identity_fields)
                or event["direction"] not in ("write", "compensate") or payload != sha256_hex(event["payload"])):
            raise ValueError("Invalid Saga intent binding")
        identity = tid, step, event["direction"], payload
        if keys.setdefault(key, identity) != identity:
            raise ValueError("Idempotency key reused with a different payload")
        reviewed = event["direction"] == "compensate" and event["payload"].get("reviewed")
        if last and last["outcome"] == "unknown" and not (reviewed and last["direction"] == "write"):
            raise ValueError("Write outcome is unknown")
        steps[step] = dict(event, outcome="unknown")
    else:
        if (not last or last["outcome"] != "unknown" or event["intent_digest"] != last["intent_digest"]
                or event["outcome"] not in ("unknown", "acknowledged", "partial", "rejected", "reviewed", "restored")):
            raise ValueError("Unmatched Saga outcome")
        last["outcome"] = event["outcome"]


def describe(tx, resources, history):
    steps, unknown = [], []
    for row in tx.steps:
        saved = history.get(row.step_id, {})
        unconfirmed = row.status in (SagaStatus.RUNNING, SagaStatus.ROLLING_BACK) and (
            not row.receipt or not row.receipt.after_versions or row.status == SagaStatus.ROLLING_BACK)
        outcome = saved.get("outcome", "unknown" if unconfirmed else "legacy" if row.receipt else "not_attempted")
        if outcome == "unknown":
            unknown.append(row.step_id)
        steps.append(dict(step_id=row.step_id, adapter=row.adapter, status=row.status.value,
                          direction=saved.get("direction"), payload_digest=saved.get("payload_digest"),
                          idempotency_digest=sha256_hex(saved["idempotency_key"]) if saved else None, outcome=outcome))
    if unknown and tx.status in TERMINAL:
        raise ValueError("Terminal Saga contains unresolved side effects")
    return dict(tx_id=tx.tx_id, approval_id=tx.approval_id, status=tx.status.value,
                resource_ids=resources, steps=steps, unknown_steps=tuple(unknown))
