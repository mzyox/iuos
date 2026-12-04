"""Durably pair an approval snapshot with the Ring-0 entry authenticating its digest."""

from contextlib import closing
import json
import sqlite3
from threading import RLock

from iuos.domain import (
    ApprovalStatus, ApprovalTicket, AuditEntry, SagaStatus, ScheduledOperation, WriteReceipt,
    canonical_json, sha256_hex,
)


def _decode_ticket(data):
    return ApprovalTicket(**{
        **data, "status": ApprovalStatus(data["status"]),
        "operations": tuple(ScheduledOperation(**item) for item in data["operations"]),
        "receipts": tuple(WriteReceipt(**item) for item in data["receipts"]),
    })


class ApprovalHistory:
    def __init__(self, db_path):
        self.db_path = db_path
        self._audit_lock = RLock()
        self._bridge = None
        # A second kernel would have independent Ring-0 leases and could retire
        # the live kernel's tokens. SQLite releases this OS lock on process exit.
        self._owner = sqlite3.connect(db_path.with_suffix(".owner.sqlite3"), timeout=0, check_same_thread=False)
        try:
            self._owner.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            self.close()
            raise RuntimeError("Kernel state directory is already in use or inaccessible") from exc
        try:
            with closing(sqlite3.connect(db_path)) as connection, connection:
                connection.execute("""CREATE TABLE IF NOT EXISTS approval_events (
                    seq INTEGER PRIMARY KEY, audit_json TEXT NOT NULL, ticket_json TEXT NOT NULL)""")
                connection.execute("""CREATE TABLE IF NOT EXISTS execution_intents (
                    execution_id TEXT PRIMARY KEY, actor TEXT NOT NULL, action TEXT NOT NULL, payload TEXT NOT NULL)""")
        except BaseException:
            self.close()
            raise

    def close(self):
        if self._bridge is not None:
            self._bridge.close()
            self._bridge = None
        self._owner.close()

    def load(self, ring0):
        with self._audit_lock:
            if self._bridge is not None:
                raise RuntimeError("Approval history already bound")
            with closing(sqlite3.connect(self.db_path)) as conn:
                version, = conn.execute("PRAGMA user_version").fetchone()
                sealed = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ring0_state'").fetchone()
                if version not in (0, 1) or (version == 1 and not sealed):
                    raise ValueError("Missing or incompatible sealed approval history")
            tickets = self._restore(ring0)
            self._bridge = ring0
            ring0.bind_history(self.db_path, self._audit_lock, initialize=not sealed)
            if not version:
                with closing(sqlite3.connect(self.db_path)) as conn, conn:
                    conn.execute("PRAGMA synchronous=FULL")
                    conn.execute("PRAGMA user_version=1")
            return tickets

    def _restore(self, ring0):
        tickets = {}
        with closing(sqlite3.connect(self.db_path)) as connection:
            cursor = connection.execute("SELECT seq, audit_json, ticket_json FROM approval_events ORDER BY seq")
            while rows := cursor.fetchmany(256):
                entries = []
                for seq, audit_json, ticket_json in rows:
                    entry, data = AuditEntry(**json.loads(audit_json)), json.loads(ticket_json)
                    execution = entry.action in ("execution.started", "execution.completed", "execution.reconciliation_required")
                    subject = data["after"]["execution_id"] if execution else data["approval_id"]
                    if seq != entry.seq or subject != entry.subject_id or sha256_hex(data) != entry.payload_digest:
                        raise ValueError(f"Approval history digest mismatch at sequence {seq}")
                    entries.append(entry)
                    if not execution:
                        tickets[entry.subject_id] = _decode_ticket(data)
                ring0.extend_audit(entries)
        return tickets

    def record(self, ring0, actor, action, ticket):
        with self._audit_lock:
            self._record_event(ring0, actor, action, ticket.approval_id, ticket)

    def begin_execution(self, actor, action, before, after):
        payload = canonical_json({"before": before, "after": after})
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("INSERT INTO execution_intents VALUES (?, ?, ?, ?)",
                               (before.execution_id, actor, action, payload))

    def pending_executions(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return [(key, actor, action, json.loads(payload)) for key, actor, action, payload in
                    connection.execute("SELECT execution_id, actor, action, payload FROM execution_intents ORDER BY rowid")]

    def discard_intent(self, subject):
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("DELETE FROM execution_intents WHERE execution_id = ?", (subject,))

    def finish_execution(self, ring0, actor, action, subject, payload):
        with self._audit_lock:
            self._record_event(ring0, actor, action, subject, payload, execution=True)

    def _record_event(self, ring0, actor, action, subject, payload, *, execution=False):
        entry = ring0.prepare_audit(actor, action, subject, sha256_hex(payload))
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as connection, connection:
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("INSERT INTO approval_events VALUES (?, ?, ?)",
                               (entry.seq, canonical_json(entry), canonical_json(payload)))
            if execution:
                connection.execute("DELETE FROM execution_intents WHERE execution_id = ?", (subject,))
            if self._bridge is not ring0:
                raise RuntimeError("Wrong Ring-0 history owner")
            ring0.commit_audit(connection, entry)


def interrupted_outcome(ticket, wal_store):
    if ticket.status == ApprovalStatus.PENDING:
        return ApprovalStatus.EXPIRED, "Kernel restarted before decision. Stage a new approval.", ()
    try:
        transaction = wal_store.get_transaction(ticket.tx_id)
    except KeyError:
        return ApprovalStatus.ROLLED_BACK, "Kernel restarted before dispatch created its transaction.", ()
    status = ApprovalStatus.RECOVERY_REQUIRED
    if transaction.status in (SagaStatus.COMMITTED, SagaStatus.ROLLED_BACK):
        status = ApprovalStatus(transaction.status.value)
    receipts = tuple(step.receipt for step in transaction.steps if step.receipt is not None)
    return status, "Recovered approval status from the saga WAL after kernel restart.", receipts
