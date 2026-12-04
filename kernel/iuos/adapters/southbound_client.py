"""Validate each uncached southbound read and bind writes to the approved transaction."""

from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import hmac
import json
from math import isfinite
from os import environ
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from iuos.domain import AdapterHealth, canonical_json, sha256_hex
from southbound_kit.mock_receiver.physical import stock
from southbound_kit.mock_receiver.validation import validate, validate_wire, negotiate
from iuos.domain.execution_capability import CapabilityTable

from .http_client import AdapterError, _NoRedirects


class SouthboundError(AdapterError):
    def __init__(self, status, body):
        error = body.get("error", {})
        self.code = error.get("code", "UPSTREAM_UNAVAILABLE")
        self.retryable = error.get("retryable") is True
        self.details = error.get("details", {})
        self.field_path = error.get("field_path", "")
        where = f" at {self.field_path}" if self.field_path else ""
        super().__init__(f"{self.code}{where}: {error.get('message', status)}", status=status)


def _unique_fields(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError(f"Duplicate southbound JSON field: {key}")
        data[key] = value
    return data


class PlaneB:
    def __init__(self, settings, plant, model, limit, stale_seconds):
        self.plant, self.model, self.limit = plant, model, limit
        url = settings["adapter_url"].rstrip("/")
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                or parts.password is not None or parts.fragment or parts.query):
            raise ValueError("Invalid southbound.adapter_url")
        self.version = settings.get("protocol_version", "1.0")
        negotiate(self.version, self.version, model)
        suffix = "/api/adapter/v1.1" if self.version == "1.1" else "/api/adapter/v1"
        if "/api/adapter/" in parts.path and not url.endswith(suffix):
            raise ValueError("Southbound endpoint and selected version disagree")
        self.url = url if url.endswith(suffix) else url + suffix
        self.legacy_url = self.url.removesuffix(suffix) + "/api/adapter/v1"
        self.source_id = settings.get("source_id", plant)
        self.key_env = settings.get("dispatch_key_env", "")
        if self.key_env == "IUOS_APPROVAL_TOKEN":
            raise ValueError("Southbound dispatch and out-of-band approval require separate credentials")
        self.stale_seconds = float(stale_seconds)
        if not isfinite(self.stale_seconds) or self.stale_seconds <= 0:
            raise ValueError("poll_stale_seconds must be finite and positive")
        self.probe = settings.get("validation_probe", False)
        if type(self.probe) is not bool:
            raise ValueError("validation_probe must be a boolean")
        self.timeout = float(settings.get("timeout_seconds", 60))
        self.opener = build_opener(ProxyHandler({}), _NoRedirects())
        self.scope = ContextVar("approved_southbound_transaction", default=None)

    def _http(self, path, body=None, headers=None, *, legacy=False):
        data = canonical_json(body).encode() if body is not None else None
        url = self.legacy_url if legacy else self.url
        req = Request(url + "/" + path, data=data, headers={"Content-Type": "application/json", **(headers or {})})
        try:
            res = self.opener.open(req, timeout=self.timeout)
        except HTTPError as exc:
            with exc:
                try:
                    error = json.loads(exc.read(1024 * 1024))
                except (ValueError, UnicodeError):
                    error = {}
            raise SouthboundError(exc.code, error) from None
        except (URLError, OSError) as exc:
            raise AdapterError("Southbound connection unavailable") from exc
        with res:
            data = res.read(8 * 1024 * 1024 + 1)
            if len(data) > 8 * 1024 * 1024:
                raise AdapterError("Southbound response exceeds the protocol body limit")
            return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)

    def snapshot(self):
        path = "snapshot?bypass_cache=true"
        if self.version == "1.1":
            version = self.description()["protocol_version"]
            view = (validate_wire("1.1", "snapshot", self._http(path)) if version == "1.1"
                    else validate("snapshot", self._http(path, legacy=True)))
        else:
            view = validate("snapshot", self._http(path))
        if view["consistency"] != "revision_checked":
            raise ValueError("Southbound snapshot must be revision_checked")
        if (view["plant_namespace"] != self.plant or view["plant"]["plant_namespace"] != self.plant
                or view.get("source_id", view["plant_namespace"]) != self.source_id
                or view["plant"]["planning_model"] != self.model or not view["revisions"]):
            raise ValueError("Southbound snapshot source, planning model or revision vector mismatch")
        stock(view["materials"], {o["order_id"] for o in view["orders"]},
              {op["operation_id"] for op in view["processes"]["operations"]})
        return view

    def description(self):
        path = "health?bypass_cache=true"
        try:
            response = (validate_wire("1.1", "health", self._http(path)) if self.version == "1.1"
                        else validate("health", self._http(path)))
        except SouthboundError as exc:
            if self.version != "1.1" or exc.status != 404:
                raise
            negotiate(self.version, "1.0", self.model)
            response = validate("health", self._http(path, legacy=True))
        if response["protocol_version"] == "1.1":
            if self.model not in response["planning_models"] or response.get("source_id", self.plant) != self.source_id:
                raise ValueError("Southbound planning model or source unavailable")
        if response["plant_namespace"] != self.plant:
            raise ValueError("Southbound health belongs to another plant")
        return response

    def execution_capabilities(self, witnesses=()):
        return CapabilityTable.from_health(self.description(), self.plant, self.source_id, witnesses)

    def health(self):
        response = self.description()
        return {k: AdapterHealth(v["ready"], v.get("detail", "")) for k, v in response["domains"].items()
                if v.get("available", True)}

    @contextmanager
    def authorized(self, tx_id, plan):
        token = self.scope.set({"tx_id": tx_id, "versions": dict(plan.version_tokens) if plan else None,
                                "plan_snapshot_id": plan.snapshot_id if plan else None, "prepared": {}})
        try:
            yield
        finally:
            self.scope.reset(token)

    def authorized_call(self, action, body):
        if self.version == "1.1":
            raise PermissionError("The v1.1 adapter is read-only pending target acceptance")
        if self.scope.get() is None:
            raise PermissionError("Southbound writes require an approved Saga transaction")
        key = environ.get(self.key_env)
        if not key or len(key.encode()) < 32 or key == environ.get("IUOS_APPROVAL_TOKEN"):
            raise PermissionError("Missing or unsafe workstation dispatch credential")
        digest = sha256_hex({"action": action, "plant_namespace": self.plant, "request": body})
        headers = {"X-IUOS-Dispatch-Signature": hmac.new(key.encode(), digest.encode("ascii"), sha256).hexdigest()}
        if self.probe:
            headers["X-IUOS-Validation-Probe"] = "1"
        path = "commits" if action == "commit" else "compensations"
        path += "?bypass_cache=true"
        try:
            return self._http(path, body, headers)
        except (OSError, AdapterError, ValueError) as exc:
            if isinstance(exc, SouthboundError) and exc.status < 500:
                raise
            # Delivery may have completed. Replay only this transaction's exact idempotent request.
            return self._http(path, body, headers)
