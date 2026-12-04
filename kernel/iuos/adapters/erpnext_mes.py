"""Read ERPNext Job Cards and update their approved dispatch assignments."""

from dataclasses import replace
from functools import partial
from threading import RLock

from iuos.domain import WriteReceipt, sha256_hex
from iuos.domain.instances import instance_fields
from iuos.domain.plant_time import plant_zone

from ._frappe import FrappeClient, id_filter
from ._job_card_progress import execution, planned_window
from ._values import plain_json
from .http_client import AdapterError, OptimisticLockError, ReadBackMismatchError

_DOCTYPE = "Job Card"
_VERSION = "custom_iuos_process_version"
_WRITABLE = ("workstation", _VERSION)


class ERPNextMesAdapter:
    tracks_window = True

    def __init__(self, base_url, api_key="", api_secret="", site_host="frontend", *,
                 transport=None, resource_aliases=None, site_timezone="UTC", plant_namespace="", work_order_ids=None):
        self._erp = FrappeClient(base_url, api_key, api_secret, site_host, transport)
        self._lock = RLock()
        self._plant = plant_namespace
        self._orders = None if work_order_ids is None else frozenset(work_order_ids)
        self._native = {canonical: native for native, canonical in (resource_aliases or {}).items()}
        self._zone = plant_zone(site_timezone)
        self._execution = partial(execution, aliases=dict(resource_aliases or {}), zone=self._zone)

    def health(self):
        return self._erp.ping()

    def _cards(self, order_ids):
        if order_ids is not None and not order_ids:
            return {}
        wanted = None if order_ids is None else set(order_ids)
        if self._orders is not None:
            wanted = self._orders if wanted is None else self._orders & wanted
        if self._plant:
            field = "custom_iuos_plant_namespace"
            filters = ((field, "=", self._plant), ("docstatus", "=", 1), *id_filter("name", wanted))
            orders = self._erp.list("Work Order", ("name", "docstatus", field), filters)
            wanted = {r["name"] for r in orders if r.get(field) == self._plant and r["docstatus"] == 1
                      and (wanted is None or r["name"] in wanted)}
        if wanted is not None and not wanted:
            return {}
        rows = self._erp.list(_DOCTYPE, ("name", "work_order"), id_filter("work_order", wanted))
        return {row["name"]: self._card(row["name"]) for row in rows
                if wanted is None or row["work_order"] in wanted}

    def _card(self, name):
        return self._erp.document("GET", _DOCTYPE, name)

    def read_executions(self, order_ids=None):
        return tuple(self._execution(row) for row in self._cards(order_ids).values()
                     if row.get("docstatus") != 2)

    def read_snapshot(self, order_ids):
        if not order_ids:
            return (), {}
        cards = self._cards(None)
        return (tuple(self._execution(row) for row in cards.values() if row.get("docstatus") != 2),
                _versions(cards, order_ids))

    def read_versions(self, order_ids):
        return _versions(self._cards(order_ids), order_ids)

    def transition_execution(self, *_args, **_kwargs):
        raise PermissionError("Report operations directly in ERPNext Job Card.")

    def prepare_write(self, records, expected_versions):
        order_ids = tuple(sorted({record.order_id for record in records}))
        with self._lock:
            cards = self._cards(order_ids)
            before = _versions(cards, order_ids)
            if before != expected_versions:
                raise OptimisticLockError("ERPNext Job Card versions changed")
            originals, updates = _updates(records, cards, self._execution, self._native, self._zone)
            return WriteReceipt("execution", before, {},
                                {"cards": originals, "written": {}, "revisions": {}, "intended": updates})

    def write_executions(self, records, expected_versions):
        order_ids = tuple(sorted({record.order_id for record in records}))
        with self._lock:
            cards = self._cards(order_ids)
            before_versions = _versions(cards, order_ids)
            if before_versions != expected_versions:
                raise OptimisticLockError("ERPNext Job Card versions changed")
            originals, updates = _updates(records, cards, self._execution, self._native, self._zone)
            attempted, written, revisions = {}, {}, {}
            try:
                for name, fields in updates.items():
                    attempted[name] = originals[name]
                    try:
                        saved = self._put(name, fields, cards[name]["modified"])
                        _record_reply(name, saved, fields, written, revisions)
                    except OptimisticLockError:
                        # The server rejected the write without changing this card.
                        attempted.pop(name)
                        raise
                    stored = self._card(name)
                    if revisions.get(name, stored["modified"]) != stored["modified"]:
                        raise OptimisticLockError(f"ERPNext Job Card {name} changed after update")
                    if name in revisions or _dispatch_fields(stored) == fields:
                        _record_reply(name, stored, fields, written, revisions)
                    if any(stored.get(key) != value for key, value in fields.items()
                           if key in ("expected_start_date", "expected_end_date") and value):
                        raise ReadBackMismatchError(f"ERPNext Job Card {name} has a different planned window")
                after = self._cards(order_ids)
                if any(name not in after or after[name]["modified"] != revision for name, revision in revisions.items()):
                    raise OptimisticLockError("ERPNext Job Card changed during dispatch")
                if any(name not in after or self._execution(after[name]) != row
                       for row in records for name in (row.execution_id,)):
                    raise ReadBackMismatchError("ERPNext Job Card assignment differs after update")
            except Exception as exc:
                if attempted:
                    try:
                        self._restore(attempted, written, revisions, allow_partial=True)
                    except Exception as restore_error:
                        exc.add_note(f"ERPNext rollback failed: {restore_error}")
                        exc.recovery_required = True
                        exc.recovery_receipt = WriteReceipt(
                            "execution", before_versions, {},
                            {"cards": attempted, "written": written, "revisions": revisions,
                             "intended": {key: updates[key] for key in attempted}},
                        )
                raise
            return WriteReceipt("execution", before_versions, _versions(after, order_ids),
                                {"cards": originals, "written": written, "revisions": revisions})

    def _put(self, name, fields, modified):
        try:
            # Frappe v16 checks this timestamp under its document update lock.
            return self._erp.document("PUT", _DOCTYPE, name, {**fields, "modified": modified})
        except AdapterError as exc:
            if exc.status in (409, 417) and self._card(name)["modified"] != modified:
                raise OptimisticLockError(f"ERPNext Job Card {name} changed before update") from exc
            raise

    def _restore(self, prior, written, revisions, *, allow_partial):
        for name, fields in reversed(tuple(prior.items())):
            row = self._card(name)
            current = _dispatch_fields(row)
            if fields != current:
                if self._execution(row).assignment_locked() or row.get("docstatus") == 2:
                    raise OptimisticLockError(f"ERPNext Job Card {name} has actuals or is cancelled")
                expected = written.get(name)
                revision = revisions.get(name)
                matches = current == expected and (not allow_partial or revision is not None)
                if allow_partial and expected is not None and revision is not None and revision == row["modified"]:
                    matches = all(value in (fields[key], expected[key]) for key, value in current.items())
                if not matches or (revision is not None and revision != row["modified"]):
                    raise OptimisticLockError(f"ERPNext Job Card {name} changed before compensation")
                # Keep the last observed revision if the restore request fails. A retry
                # also accepts a readback of the already-restored fields.
                written[name], revisions[name] = current, row["modified"]
                saved = self._put(name, fields, row["modified"])
                _record_reply(name, saved, fields, written, revisions)
            if _dispatch_fields(self._card(name)) != fields:
                raise ReadBackMismatchError(f"ERPNext Job Card compensation differs for {name}")

    def recovery_preview(self, receipt):
        rows = {}
        with self._lock:
            for name, prior in receipt.compensation["cards"].items():
                current = self._card(name)
                if current["name"] != name or current["work_order"] not in receipt.before_versions:
                    raise OptimisticLockError(f"ERPNext Job Card {name} belongs to another work order")
                rows[name] = {"current": _dispatch_fields(current), "revision": current["modified"],
                              "restore": plain_json(prior)}
        return rows

    def compensate(self, receipt, *, reviewed=None):
        order_ids = tuple(receipt.after_versions or receipt.before_versions)
        with self._lock:
            before = self.read_versions(order_ids)
            saved = plain_json(receipt.compensation)
            written, revisions = dict(saved.get("written", {})), dict(saved.get("revisions", {}))
            if not receipt.after_versions or before != receipt.after_versions:
                written = {name: fields for name, fields in written.items() if name in revisions}
            if reviewed is not None:
                reviewed = plain_json(reviewed)
                if self.recovery_preview(receipt) != reviewed:
                    raise OptimisticLockError("ERPNext Job Cards changed after the recovery review")
                written = {name: row["current"] for name, row in reviewed.items()}
                revisions = {name: row["revision"] for name, row in reviewed.items()}
            try:
                self._restore(saved["cards"], written, revisions, allow_partial=not receipt.after_versions)
            except Exception as exc:
                if reviewed is None:
                    exc.recovery_receipt = replace(receipt, compensation={**saved, "written": written, "revisions": revisions})
                raise
            return WriteReceipt("execution", before, self.read_versions(order_ids))


def _dispatch_fields(row):
    fields = {key: row.get(key) or "" for key in _WRITABLE}
    fields.update(expected_start_date=row.get("expected_start_date") or None,
                  expected_end_date=row.get("expected_end_date") or None, time_required=row.get("time_required") or 0)
    fields["scheduled_time_logs"] = [{key: log.get(key) for key in ("from_time", "to_time", "time_in_mins")}
                                     for log in row.get("scheduled_time_logs") or ()]
    return fields


def _record_reply(name, saved, fields, written, revisions):
    acknowledged = isinstance(saved, dict) and saved.get("name") == name
    written[name] = _dispatch_fields({**fields, **saved}) if acknowledged else fields
    if acknowledged and saved.get("modified") is not None:
        revisions[name] = saved["modified"]
    else:
        revisions.pop(name, None)


def _updates(records, cards, project, native, zone):
    originals, updates, seen = {}, {}, set()
    for record in records:
        name = record.execution_id
        row = cards.get(name)
        if row is None or row.get("docstatus") == 2:
            raise AdapterError(f"ERPNext requires an active Job Card for {name}")
        current = project(row)
        if ((record.order_id, record.operation_id) != (current.order_id, current.operation_id)
                or instance_fields(record) != instance_fields(current)):
            raise AdapterError(f"ERPNext Job Card {name} belongs to another operation")
        if (record.state, record.completed_quantity) != (current.state, current.completed_quantity):
            raise AdapterError(f"ERPNext manages progress through its Job Card workflow for {name}")
        if name in seen:
            raise AdapterError(f"Duplicate ERPNext Job Card {name}")
        seen.add(name)
        if current.assignment_locked() and record != current:
            raise ValueError("已开工的 Job Card 必须保留资源、工艺版本和报工实绩。")
        if record == current:
            continue
        originals[name] = _dispatch_fields(row)
        updates[name] = {**originals[name], "workstation": native.get(record.resource_id, record.resource_id),
                         _VERSION: record.process_version}
        if (record.starts_at, record.ends_at) != (current.starts_at, current.ends_at):
            updates[name].update(planned_window(record, zone))
    return originals, updates


def _versions(cards, order_ids):
    versions = {order: [] for order in order_ids}
    for name, row in cards.items():
        if row["work_order"] in versions:
            versions[row["work_order"]].append((name, row["modified"]))
    return {order: sha256_hex(sorted(tokens)) for order, tokens in versions.items()}
