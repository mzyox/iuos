"""Atomic transaction, write intent and receipt history in the original SQLite WAL."""

from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
import sqlite3

from iuos.domain import SagaStatus, WriteReceipt, canonical_json, sha256_hex

from ._saga_journal import TERMINAL, append, describe, initialize, inspect, track_event


def _current(states, tid):
    if tid not in states:
        raise KeyError(tid)
    return states[tid]


def _check(tx, resources, history, reviewed):
    report = describe(tx, resources, history)
    for key in report["unknown_steps"]:
        step = next(s for s in tx.steps if s.step_id == key)
        direction = history.get(key, {}).get("direction")
        if (not reviewed or not reviewed.get(key) or not step.receipt or direction == "compensate"
                or not direction and step.status == SagaStatus.ROLLING_BACK):
            raise ValueError(f"Write outcome is unknown for {tx.tx_id}/{key}")
    return report


def _replace(db, tx, resources, previous, event):
    body = canonical_json(tx)
    result = db.execute("UPDATE saga_transactions SET transaction_json=? WHERE tx_id=? AND transaction_json=?",
                        (body, tx.tx_id, canonical_json(previous)))
    if result.rowcount != 1:
        raise ValueError(f"Saga transaction is missing or changed: {tx.tx_id}")
    append(db, tx.tx_id, canonical_json(resources), body, event)


class SagaWalStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            if db.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                raise RuntimeError("Saga storage requires SQLite WAL")
            db.execute("BEGIN IMMEDIATE")
            initialize(db)
            inspect(db)

    @contextmanager
    def _connect(self, *, write=False):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def _snapshot(self):
        with self._connect() as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            return inspect(db)

    def create(self, transaction, resource_ids, *, binding=None):
        tid, ids, body = transaction.tx_id, canonical_json(resource_ids), canonical_json(transaction)
        with self._connect(write=True) as db:
            inspect(db)
            db.execute("INSERT INTO saga_transactions VALUES (?, ?, ?)", (tid, ids, body))
            append(db, tid, ids, body, dict(kind="create", binding=binding))

    def update(self, transaction, *, previous=None, event=None):
        tid = transaction.tx_id
        with self._connect(write=True) as db:
            states, history, keys = inspect(db)
            current, resources = _current(states, tid)
            if current.status in TERMINAL or (previous is None and history[tid]) or (
                    previous is not None and current != previous):
                raise ValueError(f"Saga transaction is missing or changed: {tid}")
            if (current.approval_id != transaction.approval_id or current.created_at != transaction.created_at
                    or [(s.step_id, s.adapter) for s in current.steps] != [(s.step_id, s.adapter) for s in transaction.steps]):
                raise ValueError("Saga identity changed")
            if event:
                track_event(history[tid], keys, tid, event)
            elif any(v["outcome"] == "unknown" for v in history[tid].values()):
                raise ValueError("Write outcome is unknown")
            describe(transaction, resources, history[tid])
            _replace(db, transaction, resources, current, event or dict(kind="transition"))

    def resource_ids(self, tx_id):
        return _current(self._snapshot()[0], tx_id)[1]

    def get_transaction(self, tx_id):
        return _current(self._snapshot()[0], tx_id)[0]

    def scan_inflight(self):
        """Read one consistent snapshot. No adapter calls, writes or recovery on startup."""
        states, history, _ = self._snapshot()
        reports = [describe(tx, resources, history[tid]) for tid, (tx, resources) in states.items()]
        return tuple(row for row in reports if SagaStatus(row["status"]) not in TERMINAL)

    def assert_reconciled(self, tx_id, *, reviewed_steps=None):
        states, history, _ = self._snapshot()
        _check(*_current(states, tx_id), history[tx_id], reviewed_steps)

    def claim_recovery(self, previous, reviewed_steps, approval_id):
        tid = previous.tx_id
        with self._connect(write=True) as db:
            states, history, _ = inspect(db)
            tx, resources = _current(states, tid)
            if tx != previous or tx.status in TERMINAL:
                raise ValueError("Saga changed before recovery")
            _check(tx, resources, history[tid], reviewed_steps)
            claimed = replace(tx, status=SagaStatus.ROLLING_BACK)
            _replace(db, claimed, resources, tx, dict(kind="claim", approval_id=approval_id))
            return claimed

    def reconcile_intent(self, tx_id, step_id, lookup, *, approval_id):
        """Consume a keyed, authorized receiver-ledger read, never infer a result from an absent receipt."""
        states, histories, _ = self._snapshot()
        tx, _ = _current(states, tx_id)
        intent = histories[tx_id][step_id]
        if (intent["outcome"] != "unknown" or not isinstance(approval_id, str) or not approval_id.strip()
                or approval_id in (tx.approval_id, intent["approval_id"])):
            raise ValueError("Expected an unresolved intent and a separate approval")
        reply = lookup(intent["idempotency_key"])
        if not reply or any(reply.get(k) != intent[k] for k in ("direction", "payload_digest", "idempotency_key")):
            raise ValueError("Unmatched authoritative receipt")
        receipt = reply.get("receipt")
        step = next(s for s in tx.steps if s.step_id == step_id)
        if not isinstance(receipt, WriteReceipt) or receipt.adapter != step.adapter or not receipt.after_versions:
            raise ValueError("Incomplete authoritative receipt")
        reverse = intent["direction"] == "compensate"
        if (dict(receipt.before_versions) != intent["expected_versions"]
                or set(receipt.after_versions) != set(receipt.before_versions)):
            raise ValueError("Receipt does not cover intended versions")
        resolved = replace(step, status=SagaStatus.ROLLED_BACK if reverse else SagaStatus.RECOVERY_REQUIRED,
                           receipt=step.receipt if reverse else receipt)
        result = replace(tx, status=SagaStatus.RECOVERY_REQUIRED,
                         steps=tuple(resolved if s == step else s for s in tx.steps))
        event = dict(kind="outcome", step_id=step_id, outcome="restored" if reverse else "acknowledged",
                     intent_digest=intent["intent_digest"], approval_id=approval_id, receipt=receipt)
        self.update(result, previous=tx, event=event)
        return result
