"""Read and update frePPLe Community manufacturing order allocations."""

from dataclasses import replace
from threading import RLock
from urllib.parse import quote, urlsplit

from iuos.domain import ScheduleAllocation, WriteReceipt

from ._frepple_records import _quantity, _record_reply, _same_fields, _version_row, _versions, _writable
from ._frepple_records import allocation_reference, decode_reference, has_unit_quantity
from iuos.domain.instances import instance_key
from ._frepple_recovery import FreppleRecovery
from ._frepple_resources import resources
from ._frepple_web import FreppleGridWriter
from iuos.domain.plant_time import allocation_minutes
from ._values import timestamp
from .http_client import (
    AdapterError, HttpClient, OptimisticLockError, ReadBackMismatchError, UrllibHttpTransport, basic_auth_headers,
)

_PLANS = "manufacturingorder"
_REST = "/api/input/"


class FreppleApsAdapter(FreppleRecovery, HttpClient):
    def __init__(self, base_url, username="", password="", *, shift_start="08:00", plant_timezone="UTC",
                 transport=None, grid_writer=None, resource_aliases=None, order_prefix="", operation_prefix="",
                 explicit_quantity=False):
        super().__init__(base_url, basic_auth_headers(username, password), transport)
        self._shift_start = shift_start
        self._plant_timezone = plant_timezone
        self._order_prefix = order_prefix
        self._operation_prefix = operation_prefix
        self._explicit_quantity = explicit_quantity
        self._grid = grid_writer if grid_writer is not None else (
            FreppleGridWriter(base_url, username, password)
            if isinstance(self.transport, UrllibHttpTransport) and username else None
        )
        self._session_reads = False
        self._lock = RLock()
        self.configure_resources(resource_aliases or {})

    def enable_session_reads(self):
        self._session_reads = isinstance(self._grid, FreppleGridWriter)

    def request(self, method, path, *, query=None, body=None, headers=None, timeout=10.0):
        if self._session_reads and method == "GET" and body is None and not headers:
            return self._grid.read_json(path, query, timeout)
        return super().request(method, path, query=query, body=body, headers=headers, timeout=timeout)

    def configure_resources(self, resource_aliases, *, shift_start=None, plant_timezone=None):
        aliases = dict(resource_aliases)
        reverse = {canonical: native for native, canonical in aliases.items()}
        if len(reverse) != len(aliases) or aliases.keys() & reverse.keys():
            raise AdapterError("frePPLe resource aliases must map distinct native IDs to unique canonical IDs")
        with self._lock:
            self._resource_aliases, self._native_resources = aliases, reverse if self._order_prefix else {}
            if shift_start is not None:
                self._shift_start = shift_start
            if plant_timezone is not None:
                self._plant_timezone = plant_timezone

    def health(self):
        return super().health(_REST + "resource/")

    def rows(self, model, query=None):
        path = f"{_REST}{model}/"
        seen = set()
        while path not in seen:
            seen.add(path)
            page = self.request("GET", path, query=query)
            if isinstance(page, list):
                yield from page
                return
            yield from page["results"]
            if not page.get("next"):
                return
            # Keep credentials on the configured frePPLe origin.
            link = urlsplit(page["next"])
            path = link.path + ("?" + link.query if link.query else "")
            query = None
        raise AdapterError(f"frePPLe repeated a page for {model}")

    def read_resources(self, resource_ids=None):
        if resource_ids is not None and not resource_ids:
            return ()
        with self._lock:
            return resources(self, resource_ids)

    def _plans(self, order_ids):
        sources = None if order_ids is None else {self._order_prefix + order for order in order_ids}
        if sources == set():
            return {}
        query = {"source__startswith": self._order_prefix} if self._order_prefix else None
        if sources and len(sources) == 1:
            query = {"source": next(iter(sources))}
        return {row["reference"]: row for row in self.rows(_PLANS, query)
                if row.get("source") and row["source"].startswith(self._order_prefix)
                and (sources is None or row["source"] in sources)}

    def _allocation(self, row):
        start, end = timestamp(row["startdate"]), timestamp(row["enddate"])
        if not row["operation"].startswith(self._operation_prefix):
            raise AdapterError(f"Unexpected frePPLe operation for allocation {row['reference']}")
        if self._order_prefix and row.get("demand") != row["source"]:
            raise ReadBackMismatchError(f"Unexpected frePPLe demand for allocation {row['reference']}")
        start_min, end_min = allocation_minutes(start, end, self._shift_start, self._plant_timezone)
        reference = row["reference"].removeprefix(self._order_prefix)
        allocation_id, fields = decode_reference(reference)
        return ScheduleAllocation(
            allocation_id, row["source"].removeprefix(self._order_prefix),
            row["operation"].removeprefix(self._operation_prefix),
            tuple(sorted(self._resource_aliases.get(link["resource"], link["resource"])
                         for link in row.get("resources", ()))),
            start.isoformat(), end.isoformat(), start_min, end_min,
            quantity=_quantity(row.get("quantity")) if self._explicit_quantity or has_unit_quantity(reference) else None, **fields,
        )

    def read_allocations(self, order_ids=None):
        with self._lock:
            return tuple(self._allocation(row) for row in self._plans(order_ids).values())

    def read_versions(self, order_ids):
        return _versions(self._plans(order_ids), order_ids, self._order_prefix)

    def fetch_bookings(self):
        """Fetch this plant's raw rows before the current resource aliases are known."""
        with self._lock:
            return self._plans(None)

    def read_snapshot(self, order_ids, *, bookings=None):
        """Decode bookings and revisions from one response using this snapshot's calendar."""
        if not order_ids:
            return (), {}
        with self._lock:
            rows = self._plans(None) if bookings is None else bookings
            sources = {self._order_prefix + order for order in order_ids}
            scoped = {key: row for key, row in rows.items() if row["source"] in sources}
            return tuple(self._allocation(row) for row in rows.values()), _versions(scoped, order_ids, self._order_prefix)

    def _detail(self, method, key, body=None):
        return self.request(method, f"{_REST}{_PLANS}/{quote(key, safe='')}/", body=body)

    def _change(self, row, previous):
        try:
            if previous:
                return self._detail("PUT", row["reference"], row)
            result = self.request("POST", f"{_REST}{_PLANS}/", body=[row])
            return next(iter(result), None) if isinstance(result, list) else result
        except AdapterError as exc:
            # frePPLe 9.19's django-bulk-drf viewset rejects nested resources/materials with HTTP 500.
            if exc.status == 500 and self._grid is not None:
                self._grid.write(row, create=not previous)
            else:
                raise

    def _get(self, key):
        try:
            return self._detail("GET", key)
        except AdapterError as exc:
            if exc.status == 404:
                return None
            raise

    def _remove_extra_resources(self, key, wanted):
        resources = {link["resource"] for link in wanted}
        removed = False
        for link in tuple(self.rows("operationplanresource", {"operationplan": key})):
            if link["operationplan"] == key and link["resource"] not in resources:
                self.request("DELETE", f"{_REST}operationplanresource/{int(link['id'])}/")
                removed = True
        return removed

    def _native_reference(self, canonical, current):
        key = self._order_prefix + canonical
        if self._order_prefix and canonical in current:
            if key in current:
                raise AdapterError(f"Ambiguous frePPLe allocation reference {canonical}")
            return canonical
        return key

    def _reference(self, allocation):
        tagged = not self._explicit_quantity and bool(allocation.unit_id) and allocation.quantity is not None
        return allocation_reference(allocation, unit_quantity=tagged)

    def _legacy_unit_row(self, allocation, reference, prior, current):
        if (not has_unit_quantity(reference) or prior not in current
                or prior != self._native_reference(allocation_reference(allocation), current)):
            raise AdapterError(f"frePPLe allocation identifier conflicts for {allocation.allocation_id}")
        old = current[prior]
        if (old["source"] != self._order_prefix + allocation.order_id or
                old["operation"] != self._operation_prefix + allocation.operation_id):
            raise AdapterError(f"frePPLe allocation ownership changed for {prior}")
        if old.get("status") not in ("approved", "proposed") or float(old.get("quantity_completed") or 0):
            raise OptimisticLockError(f"Cannot replace a locked frePPLe allocation {prior}")
        return _writable(old)

    def _prepare(self, allocations, current):
        originals, updates = {}, {}
        if len({row.allocation_id for row in allocations}) != len(allocations):
            raise AdapterError("Duplicate frePPLe allocation identifier")
        known = {decode_reference(k.removeprefix(self._order_prefix))[0]: k for k in current}
        for allocation in allocations:
            reference = self._reference(allocation)
            key = self._native_reference(reference, current)
            prior = known.setdefault(allocation.allocation_id, key)
            if prior != key:
                originals[prior] = self._legacy_unit_row(allocation, reference, prior, current)
                updates[prior] = None
            source = self._order_prefix + allocation.order_id
            operation = self._operation_prefix + allocation.operation_id
            old = current.get(key)
            if key in updates or (old and (old["source"], old["operation"]) !=
                                  (source, operation)):
                raise AdapterError(f"frePPLe allocation identifier conflicts for {key}")
            originals[key] = _writable(old) if old else None
            data = dict(originals[prior] or {})
            if not old:
                data.setdefault("status", "approved")
                if not self._explicit_quantity and not has_unit_quantity(reference):
                    demand = self.request("GET", f"{_REST}demand/{quote(source, safe='')}/")
                    data["quantity"] = demand["quantity"]
            if self._order_prefix:
                data["demand"] = source
            if self._explicit_quantity or has_unit_quantity(reference):
                data["quantity"] = _quantity(allocation.quantity)
            start, end = timestamp(allocation.starts_at), timestamp(allocation.ends_at)
            start_min, end_min = allocation_minutes(start, end, self._shift_start, self._plant_timezone)
            if start >= end or (start_min, end_min) != (allocation.start_min, allocation.end_min):
                raise AdapterError(f"frePPLe allocation has inconsistent times for {key}")
            existing = {link["resource"]: link for link in data.get("resources", ())}
            names = sorted({self._native_resources.get(name, name) for name in allocation.resource_ids})
            if len(names) != len(allocation.resource_ids):
                raise AdapterError(f"frePPLe allocation repeats a resource for {key}")
            data.update(reference=key, source=source, operation=operation,
                        startdate=start.isoformat(), enddate=end.isoformat(),
                        resources=[existing.get(name, {"resource": name, "quantity": 1}) for name in names])
            if old and (old.get("status") not in ("approved", "proposed") or float(old.get("quantity_completed") or 0)):
                if not _same_fields(data, originals[key]):
                    raise OptimisticLockError(f"Cannot move a locked frePPLe allocation {key}")
            updates[key] = data
        return originals, updates

    def _changes(self, allocations, current):
        originals, updates = self._prepare(allocations, current)
        operations = {instance_key(row) for row in allocations}
        definitions = {(row["source"], row["operation"]) for row in updates.values() if row is not None}
        for key, old in current.items():
            if instance_key(self._allocation(old)) in operations:
                continue
            if old.get("status") not in ("approved", "proposed") or float(old.get("quantity_completed") or 0) != 0:
                if (old["source"], old["operation"]) in definitions:
                    continue  # Preserve history for another visit of this operation.
                raise OptimisticLockError(f"frePPLe 工序 {old['operation']} 已锁定，无法删除旧排程")
            originals[key], updates[key] = _writable(old), None
        changed = {key: fields for key, fields in updates.items() if not _same_fields(fields, originals[key])}
        return {key: originals[key] for key in changed}, changed

    def prepare_write(self, allocations, expected_versions):
        order_ids = tuple(sorted({row.order_id for row in allocations}))
        with self._lock:
            current = self._plans(order_ids)
            before = _versions(current, order_ids, self._order_prefix)
            if before != expected_versions:
                raise OptimisticLockError("frePPLe allocation versions changed")
            originals, updates = self._changes(allocations, current)
            return WriteReceipt("schedule", before, {},
                                {"allocations": originals, "written": {}, "revisions": {}, "intended": updates})

    def write_allocations(self, allocations, expected_versions):
        order_ids = tuple(sorted({row.order_id for row in allocations}))
        with self._lock:
            current = self._plans(order_ids)
            before_versions = _versions(current, order_ids, self._order_prefix)
            if before_versions != expected_versions:
                raise OptimisticLockError("frePPLe allocation versions changed")
            originals, updates = self._changes(allocations, current)
            attempted, written, revisions = {}, {}, {}
            try:
                for key, row in updates.items():
                    live = self._get(key)
                    if _version_row(live) != _version_row(current.get(key)):
                        raise OptimisticLockError(f"frePPLe allocation {key} changed before update")
                    attempted[key] = originals[key]
                    if row is None:
                        self._detail("DELETE", key)
                        written[key], revisions[key] = None, None
                    else:
                        self._write_row(key, row, live, written, revisions)
                after = self._plans(order_ids)
                expected = (set(current) | set(updates)) - {key for key, row in updates.items() if row is None}
                if set(after) != expected or any(
                    _version_row(after[key]) != _version_row(current[key]) for key in expected - updates.keys()
                ) or any(after[key].get("lastmodified") != revision for key, revision in revisions.items() if key in after):
                    raise ReadBackMismatchError("frePPLe allocations changed during update")
                for row in allocations:
                    seen = after.get(self._native_reference(self._reference(row), after))
                    wanted = replace(row, resource_ids=tuple(sorted(row.resource_ids)),
                                     starts_at=timestamp(row.starts_at).isoformat(),
                                     ends_at=timestamp(row.ends_at).isoformat())
                    if seen is None or self._allocation(seen) != wanted:
                        raise ReadBackMismatchError(f"frePPLe allocation differs for {row.allocation_id}")
            except Exception as exc:
                if attempted:
                    try:
                        self._restore(attempted, written, revisions, require_revision=True)
                    except Exception as restore_error:
                        exc.add_note(f"frePPLe rollback failed: {restore_error}")
                        exc.recovery_required = True
                        exc.recovery_receipt = WriteReceipt(
                            "schedule", before_versions, {},
                            {"allocations": attempted, "written": written, "revisions": revisions,
                             "intended": {key: updates[key] for key in attempted}},
                        )
                raise
            return WriteReceipt("schedule", before_versions, _versions(after, order_ids, self._order_prefix),
                                {"allocations": originals,
                                 "written": {key: _writable(after[key]) if key in after else None for key in updates},
                                 "revisions": revisions})

    def _write_row(self, key, row, live, written, revisions):
        saved = self._change(row, live)
        _record_reply(key, saved, row, written, revisions)
        if key not in revisions:
            stored = self._get(key)
            if stored is not None and _same_fields(_writable(stored), row):
                _record_reply(key, stored, row, written, revisions)
        removed = self._remove_extra_resources(key, row["resources"])
        stored = self._get(key)
        if (stored is not None and _same_fields(_writable(stored), row) and
                (removed or key not in revisions or revisions[key] == stored.get("lastmodified"))):
            _record_reply(key, stored, row, written, revisions)

