"""Translate approved Saga steps into v1 idempotent commits and compensations."""

import json
from time import monotonic, sleep

from iuos.domain import WriteReceipt, canonical_json, sha256_hex
from iuos.domain.telemetry import measured_values

from .http_client import AdapterError, OptimisticLockError, ReadBackMismatchError
from .southbound_client import SouthboundError
from .southbound_records import outgoing


def _plain(value):
    return json.loads(canonical_json(value))


def _tokens(target, versions):
    return {k.removeprefix(target + ":"): v for k, v in versions.items() if k.startswith(target + ":")}


def _actual(view, target, ids):
    field, ident = {"control": ("control", "resource_id"), "schedule": ("schedules", "allocation_id"),
                    "execution": ("executions", "execution_id")}[target]
    rows = {}
    for r in view[field]:
        if r[ident] in ids:
            data = dict(r)
            if target == "control":
                data.pop("observed_at", None)
            rows[r[ident]] = data
    return rows


def _control_context(view, resources):
    samples = []
    for row in view["telemetry"]:
        sample = dict(row, metrics=measured_values(row["metrics"]))
        del sample["observed_at"]
        samples.append(sample)
    unaffected = [{k: v for k, v in row.items() if k != "observed_at"}
                  for row in view["control"] if row["resource_id"] not in resources]
    return sha256_hex((sorted(samples, key=canonical_json), sorted(unaffected, key=canonical_json)))


class Writable:
    def __init__(self, client, target):
        self.client, self.target = client, target

    def health(self):
        return self.client.health()[self.target]

    def _context(self):
        ctx = self.client.scope.get()
        if ctx is None:
            raise PermissionError("This southbound port requires an approved Saga transaction")
        return ctx

    def _intent(self, args, ctx, view):
        if self.target == "control":
            resources, program, expected_version = args
            ids = list(resources) if not isinstance(resources, str) else [resources]
            expected = dict.fromkeys(ids, expected_version)
            payload = {"resource_ids": ids, "structured_text": program}
        else:
            rows, expected = args
            field, ident = ("allocations", "allocation_id") if self.target == "schedule" else ("executions", "execution_id")
            ids = [getattr(r, ident) for r in rows]
            payload = {field: outgoing(rows, view, self.target)}
        bound = {self.target + ":" + k: v for k, v in expected.items()}
        if not bound.items() <= view["revisions"].items() or ctx["versions"] != view["revisions"]:
            raise OptimisticLockError("Southbound revision vector changed before Saga write")
        key = sha256_hex((ctx["tx_id"], self.target, sorted(ids)))
        body = dict(idempotency_key=key, target=self.target, expected_revisions=bound, payload=payload,
                    snapshot_id=view["snapshot_id"], plan_snapshot_id=ctx["plan_snapshot_id"], bypass_cache=True)
        before = _actual(view, self.target, ids)
        saved = {"intent": body, "ids": ids, "before": before}
        if self.target == "control":
            saved["control_context"] = _control_context(view, ids)
        if self.target == "execution":
            affected = [*payload["executions"], *before.values()]
            saved["occupancy_keys"] = sorted({"occupancy:" + r["resource_id"] for r in affected if r.get("resource_id")})
        return WriteReceipt(self.target, expected, {}, saved)

    def prepare_write(self, *args):
        ctx = self._context()
        view = self.client.snapshot()
        if view.get("pending_transactions"):
            raise AdapterError("Adapter has unresolved writes; reconcile before dispatch")
        intent = self._intent(args, ctx, view)
        ctx["prepared"][self.target] = intent
        return intent

    def _receipt(self, intent, reply):
        target = self.target
        if not isinstance(reply, dict):
            raise ReadBackMismatchError("Malformed southbound receipt")
        if (reply.get("target") != target or reply.get("receipt_id") != intent.compensation["intent"]["idempotency_key"]
                or not reply.get("compensation_token") or _tokens(target, reply["before_revisions"]) != dict(intent.before_versions)
                or (reply["after_revisions"] and set(reply["after_revisions"]) != set(reply["before_revisions"]))):
            raise ReadBackMismatchError("Southbound adapter returned an unrelated receipt")
        return WriteReceipt(target, intent.before_versions, _tokens(target, reply["after_revisions"]),
                            {**intent.compensation, "receipt": reply})

    def write(self, *args):
        ctx = self._context()
        intent = ctx["prepared"].pop(self.target)
        try:
            reply = self.client.authorized_call("commit", _plain(intent.compensation["intent"]))
            receipt = self._receipt(intent, reply)
            if set(receipt.after_versions) != set(receipt.before_versions):
                raise ReadBackMismatchError("Incomplete southbound write revision set")
        except SouthboundError as exc:
            reported = exc.details.get("recovery_receipt")
            if reported:
                exc.recovery_required = True
                try:
                    exc.recovery_receipt = self._receipt(intent, reported)
                except (ValueError, KeyError, TypeError, AttributeError, AdapterError):
                    exc.recovery_receipt = intent
            elif exc.status >= 500:
                exc.recovery_required = True
            raise
        except (OSError, AdapterError, ValueError, KeyError, TypeError, AttributeError) as exc:
            exc.recovery_required = True
            raise
        ctx["awaiting_readback"] = (self.target, reply["after_revisions"], intent.compensation)
        return receipt

    def read_for_dispatch(self):
        view = self.client.snapshot()
        ctx = self.client.scope.get()
        pending = ctx.get("awaiting_readback") if ctx else None
        if not pending or pending[0] != self.target:
            return view
        after = pending[1]
        expected = {**ctx["versions"], **after}
        changed = {k for k in expected.keys() | view["revisions"].keys() if expected.get(k) != view["revisions"].get(k)}
        saved = pending[2]
        allowed = set(saved.get("occupancy_keys", ()))
        if self.target == "control" and saved["control_context"] == _control_context(view, saved["ids"]):
            allowed.add("plant:measurements")
        if changed - allowed:
            raise OptimisticLockError("Unexpected revision change during southbound write")
        if not after.items() <= view["revisions"].items():
            raise ReadBackMismatchError("Commit receipt differs from independent read-back")
        ctx.update(versions=dict(view["revisions"]), awaiting_readback=None)
        return view

    def _restored_cut(self):
        """A controller restart can interrupt SCADA polling during independent restoration read-back."""
        deadline = None
        while True:
            try:
                return self.client.snapshot()
            except SouthboundError as exc:
                if (self.target != "control" or exc.code != "SCHEMA_INVALID" or not exc.retryable or
                        exc.details.get("reason") != "incomplete_scada_observation"):
                    raise
                now = monotonic()
                if deadline is None:
                    deadline = now + min(10.0, self.client.stale_seconds)
                if now >= deadline:
                    raise
                sleep(min(0.25, deadline - now))

    def compensate(self, receipt, *, reviewed=None):
        self._context()
        view = self.client.snapshot()
        saved = _plain(receipt.compensation)
        if "receipt" not in saved:
            if (saved["intent"]["idempotency_key"] not in view.get("pending_transactions", ())
                    and _actual(view, self.target, saved["ids"]) == saved["before"]):
                actual = _tokens(self.target, view["revisions"])
                if all(actual.get(k) == v for k, v in receipt.before_versions.items()):
                    return WriteReceipt(self.target, receipt.before_versions, receipt.before_versions)
            raise AdapterError("Unacknowledged southbound commit requires reconciliation at its adapter ledger")
        wire = saved["receipt"]
        body = dict(target=self.target, receipt=wire, idempotency_key=sha256_hex(("reverse", wire["receipt_id"], reviewed)),
                    bypass_cache=True)
        if reviewed is not None:
            body["reviewed"] = _plain(reviewed)
        try:
            reply = self.client.authorized_call("compensate", body)
        except SouthboundError as exc:
            if preview := exc.details.get("recovery_preview"):
                exc.recovery_receipt = WriteReceipt(self.target, receipt.before_versions, receipt.after_versions,
                                                    {**saved, "recovery_preview": preview})
            raise
        if (reply.get("restored") is not True or reply.get("receipt_id") != wire["receipt_id"] or
                reply.get("target") != self.target):
            raise ReadBackMismatchError("Southbound compensation returned an unrelated receipt")
        after = self._restored_cut()
        if (not reply["after_revisions"].items() <= after["revisions"].items()
                or _actual(after, self.target, saved["ids"]) != saved["before"]):
            raise ReadBackMismatchError("Southbound compensation failed independent read-back")
        return WriteReceipt(self.target, receipt.after_versions, _tokens(self.target, reply["after_revisions"]))

    def recovery_preview(self, receipt):
        self.client.snapshot()
        if preview := receipt.compensation.get("recovery_preview"):
            return _plain(preview)
        raise AdapterError("No adapter recovery preview is available")
