"""Windows ctypes client for the Ring-0 instance API."""

import ctypes
from dataclasses import asdict
import json
import os
from pathlib import Path
from threading import RLock

from ._state import StateStore

from iuos.domain import AuditEntry, LeaseGrant
from iuos.ports import Ring0Port


class Ring0Error(RuntimeError):
    """A Ring-0 operation or its native transport failed."""


class _NativeDenial(Ring0Error):
    """A complete, well-formed negative reply from the native authority."""


class ApprovalTokenExpired(_NativeDenial):
    """Ring-0 observed the end of this token's validity window."""


def _dll_path(explicit_path):
    configured = explicit_path if explicit_path is not None else os.environ.get("IUOS_RING0_DLL")
    if configured is not None:
        candidates = (Path(configured),)
    else:
        root = Path(__file__).resolve().parents[3]
        candidates = (
            root / ".tmp/rust-target/release/iuos_ring0.dll",
            root / "crates/iuos-ring0/target/release/iuos_ring0.dll",
        )
    for path in candidates:
        if path.is_file():
            return path.resolve()
    locations = ", ".join(str(path) for path in candidates)
    raise Ring0Error(f"Ring-0 DLL not found at {locations}")


def _load_library(path):
    try:
        library = ctypes.CDLL(str(path))
        signatures = (
            (library.iuos_ring0_create, (ctypes.c_char_p,), ctypes.c_void_p),
            (library.iuos_ring0_call, (ctypes.c_void_p, ctypes.c_char_p), ctypes.c_void_p),
            (library.iuos_ring0_free_string, (ctypes.c_void_p,), None),
            (library.iuos_ring0_destroy, (ctypes.c_void_p,), None),
        )
    except (OSError, AttributeError) as exc:
        raise Ring0Error(f"Cannot load Ring-0 DLL at {path}: {exc}") from exc
    for function, arguments, result in signatures:
        function.argtypes = arguments
        function.restype = result
    return library


class _NativeInstance:
    def __init__(self, library, pointer):
        self.library = library
        self.pointer = pointer

    def __del__(self):
        self.library.iuos_ring0_destroy(self.pointer)


class RustRing0Bridge(Ring0Port):
    def __init__(self, dll_path: str | os.PathLike | None = None, *, secret: str | bytes | None = None,
                 state_key: bytes | None = None):
        if isinstance(secret, str):
            secret = secret.encode("utf-8")
        if secret is not None and (not secret or b"\x00" in secret):
            raise Ring0Error("Ring-0 secret must be nonempty and contain no NUL bytes")
        path = _dll_path(dll_path)
        library = _load_library(path)
        self._check_persistence(library, path)
        pointer = library.iuos_ring0_create(secret)
        if not pointer:
            raise Ring0Error("Ring-0 instance creation failed")
        self._instance = _NativeInstance(library, pointer)
        self._state_key = state_key
        self._lock, self._store = RLock(), None

    def _check_persistence(self, library, path):
        # A disposable kernel exercises both halves of the durable protocol without
        # consuming an epoch or opening the operator's database or protected key.
        pointer = library.iuos_ring0_create(None)
        if not pointer:
            raise Ring0Error(f"Cannot create a Ring-0 probe at {path}")
        self._instance = _NativeInstance(library, pointer)
        try:
            seal = self._native("state.bind", key=list(os.urandom(32)), state=None)
            if seal["body"]["version"] != 1 or self._native("state.ack", mac=seal["mac"]) is not True:
                raise Ring0Error("Invalid durable handshake")
        except (KeyError, TypeError, Ring0Error) as exc:
            raise Ring0Error(f"Incompatible Ring-0 DLL at {path}. Rebuild using scripts/build_ring0.py") from exc
        finally:
            self._instance = None

    def bind_history(self, db_path, audit_lock, *, initialize=False):
        """Bind once after exclusive owner acquisition and complete audit-chain replay."""
        with audit_lock:
            if self._store is not None:
                raise Ring0Error("Ring-0 is already bound")
            self._lock = audit_lock
            try:
                self._store = StateStore(db_path)
                self._store.bootstrap(self._native, self._state_key, initialize)
                self._state_key = None
            except BaseException:
                self.close()
                raise

    def commit_audit(self, connection, entry):
        """Commit the event and native head together, without compensating deletion."""
        with self._lock:
            if self._store is None or self._store.audit_connection is not None:
                raise Ring0Error("Missing or reentrant Ring-0 history owner")
            self._store.audit_connection = connection
            try:
                self.extend_audit([entry])
                if connection.in_transaction:
                    raise Ring0Error("Ring-0 audit commit was not acknowledged")
            finally:
                self._store.audit_connection = None

    def _call(self, op, **parameters):
        with self._lock:
            if op.startswith("state."):
                raise Ring0Error("Private Ring-0 state operation")
            if self._store is None:
                return self._native(op, **parameters)
            if op == "audit.extend" and self._store.audit_connection is None:
                raise Ring0Error("Audit extension requires the approval transaction")
            if op not in ("lease.acquire", "token.mint", "token.verify_and_consume", "audit.extend"):
                return self._native(op, **parameters)
            try:
                seal = self._native(op, **parameters)
                self._store.save(seal)
            except BaseException:
                self.close()
                raise
            # A normal authorization rejection can also advance the durable clock.
            try:
                return self._native("state.ack", mac=seal["mac"])
            except _NativeDenial:
                raise
            except BaseException:
                self.close()
                raise

    def _native(self, op, **parameters):
        # Hold a reference until the native call and its response cleanup finish.
        instance = self._instance
        if instance is None:
            raise Ring0Error("Ring-0 bridge is closed")
        request = json.dumps({"op": op, **parameters}, allow_nan=False).encode("utf-8")
        pointer = instance.library.iuos_ring0_call(instance.pointer, request)
        if not pointer:
            raise Ring0Error("Ring-0 call returned a null response")
        try:
            response = json.loads(ctypes.string_at(pointer))
        except (UnicodeError, ValueError) as exc:
            raise Ring0Error("Ring-0 call returned invalid JSON") from exc
        finally:
            instance.library.iuos_ring0_free_string(pointer)
        if not isinstance(response, dict):
            raise Ring0Error("Ring-0 call returned an invalid response envelope")
        if response.get("ok") is False and isinstance(response.get("error"), str):
            if response["error"] == "approval token expired":
                raise ApprovalTokenExpired(response["error"])
            raise _NativeDenial(response["error"])
        if response.get("ok") is not True or "result" not in response:
            raise Ring0Error("Ring-0 call returned an invalid response envelope")
        return response["result"]

    def acquire_leases(self, holder_id, resource_ids, ttl_seconds) -> LeaseGrant:
        result = self._call("lease.acquire", holder_id=holder_id, resource_ids=tuple(resource_ids), ttl_seconds=ttl_seconds)
        return LeaseGrant(**result)

    def release_leases(self, holder_id, epoch) -> bool:
        return self._call("lease.release", holder_id=holder_id, epoch=epoch)

    def lease_status(self) -> tuple[LeaseGrant, ...]:
        return tuple(LeaseGrant(**grant) for grant in self._call("lease.status"))

    def mint_token(self, approval_id, change_digest, cert_id, epoch, expires_at_unix) -> str:
        return self._call(
            "token.mint", approval_id=approval_id, change_digest=change_digest,
            cert_id=cert_id, epoch=epoch, expires_at_unix=expires_at_unix,
        )

    def verify_and_consume_token(self, token, approval_id, change_digest, cert_id, epoch, expires_at_unix, *,
                                 lease_epoch=None) -> bool:
        return self._call(
            "token.verify_and_consume", token=token, approval_id=approval_id, change_digest=change_digest,
            cert_id=cert_id, epoch=epoch, expires_at_unix=expires_at_unix, lease_epoch=lease_epoch,
        )

    def append_audit(self, actor, action, subject_id, payload_digest) -> AuditEntry:
        result = self._call("audit.append", actor=actor, action=action, subject_id=subject_id, payload_digest=payload_digest)
        return AuditEntry(**result)

    def prepare_audit(self, actor, action, subject_id, payload_digest) -> AuditEntry:
        result = self._call("audit.prepare", actor=actor, action=action, subject_id=subject_id, payload_digest=payload_digest)
        return AuditEntry(**result)

    def extend_audit(self, entries) -> None:
        self._call("audit.extend", entries=[asdict(entry) for entry in entries])

    def list_audit(self, limit=None) -> tuple[AuditEntry, ...]:
        return tuple(AuditEntry(**entry) for entry in self._call("audit.list", limit=limit))

    def verify_audit_chain(self) -> bool:
        return self._call("audit.verify_chain")

    def close(self) -> None:
        with self._lock:
            self._instance = self._state_key = None

    def __enter__(self):
        if self._instance is None:
            raise Ring0Error("Ring-0 bridge is closed")
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
