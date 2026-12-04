"""Authenticate the exact Ring-0 Saga step on the workstation-to-bridge link."""

from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from hmac import compare_digest, new
from os import environ

from iuos.domain import sha256_hex


_VERIFIED = ContextVar("workstation_dispatch_digest", default=None)
HEADER = "X-IUOS-Dispatch-Signature"


class WorkstationLink:
    def __init__(self, env_name):
        if not env_name or env_name == "IUOS_APPROVAL_TOKEN":
            raise ValueError("Use a separate workstation dispatch key")
        secret = environ.get(env_name, "")
        if len(secret.encode()) < 32 or secret == environ.get("IUOS_APPROVAL_TOKEN"):
            raise ValueError("Missing or unsafe workstation dispatch key")
        self._key = secret.encode()

    @contextmanager
    def signed(self, headers, action, namespace, request):
        values = headers.get_all(HEADER, [])
        digest = sha256_hex(dict(action=action, plant_namespace=namespace, request=request))
        expected = new(self._key, digest.encode("ascii"), sha256).hexdigest()
        if len(values) != 1 or not compare_digest(expected.encode(), values[0].encode()):
            raise PermissionError("Workstation dispatch signature required")
        token = _VERIFIED.set((self, action, digest))
        try:
            yield
        finally:
            _VERIFIED.reset(token)

    def __call__(self, action, digest, execute):
        if _VERIFIED.get() != (self, action, digest):
            raise PermissionError("No matching signed workstation request")
        execute()
