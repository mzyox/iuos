"""Restore reviewed frePPLe dispatch changes with their optimistic-write evidence."""

from dataclasses import replace

from iuos.domain import WriteReceipt
from ._frepple_records import _record_reply, _same_fields, _writable
from ._values import plain_json
from .http_client import OptimisticLockError, ReadBackMismatchError


class FreppleRecovery:
    def _restore(self, originals, written, revisions, *, require_revision=False):
        for key, prior in reversed(tuple(originals.items())):
            current = self._get(key)
            current_fields = _writable(current) if current is not None else None
            if _same_fields(current_fields, plain_json(prior)):
                continue
            revision = (current or {}).get("lastmodified")
            if (key not in written or not _same_fields(current_fields, plain_json(written[key]))
                    or (require_revision and key not in revisions) or (key in revisions and revision != revisions[key])):
                raise OptimisticLockError(f"frePPLe allocation {key} changed before compensation")
            # Pin the canonical GET representation before a compensating write that
            # may also fail. A later retry must observe this same revision.
            written[key] = current_fields
            if revision is not None:
                revisions[key] = revision
            if prior is None:
                self._detail("DELETE", key)
                if self._get(key) is not None:
                    raise ReadBackMismatchError(f"frePPLe failed to delete allocation {key}")
                continue
            prior = plain_json(prior)
            saved = self._change(prior, current)
            _record_reply(key, saved, prior, written, revisions)
            self._remove_extra_resources(key, prior["resources"])
            current = self._get(key)
            if current is None or not _same_fields(_writable(current), prior):
                raise ReadBackMismatchError(f"frePPLe compensation differs for {key}")

    def recovery_preview(self, receipt):
        rows = {}
        saved = receipt.compensation
        sources = {self._order_prefix + order for order in receipt.before_versions}
        with self._lock:
            for key, prior in saved["allocations"].items():
                current = self._get(key)
                evidence = prior or saved.get("written", {}).get(key) or saved.get("intended", {}).get(key)
                if current is not None and (
                    current["reference"] != key or current["source"] not in sources
                    or (evidence and (current["source"], current["operation"]) !=
                        (evidence["source"], evidence["operation"]))
                ):
                    raise OptimisticLockError(f"frePPLe allocation {key} belongs to another operation")
                deleted = any(key in saved.get(field, {}) and saved[field][key] is None
                              for field in ("intended", "written"))
                if prior is not None and current is None and not deleted:
                    raise OptimisticLockError(f"frePPLe allocation {key} has been removed")
                rows[key] = {"current": _writable(current) if current is not None else None,
                             "revision": current.get("lastmodified") if current is not None else None,
                             "restore": plain_json(prior)}
        return rows

    def compensate(self, receipt, *, reviewed=None):
        order_ids = tuple(receipt.after_versions or receipt.before_versions)
        with self._lock:
            before = self.read_versions(order_ids)
            saved = receipt.compensation
            written, revisions = dict(saved.get("written", {})), dict(saved.get("revisions", {}))
            # Old receipts may lack per-row revisions. The recorded order digest
            # still proves the version if it matches. Value equality alone cannot
            # distinguish a later identical external write from the original.
            for key, row in tuple(written.items()):
                order = row["source"].removeprefix(self._order_prefix) if row else None
                if key not in revisions and (not order or before.get(order) != receipt.after_versions.get(order)
                                             or order not in receipt.after_versions):
                    written.pop(key)
            if reviewed is not None:
                if self.recovery_preview(receipt) != plain_json(reviewed):
                    raise OptimisticLockError("frePPLe allocations changed after the recovery review")
                written = {key: row["current"] for key, row in reviewed.items()}
                revisions = {key: row["revision"] for key, row in reviewed.items() if row["revision"] is not None}
            try:
                self._restore(saved["allocations"], written, revisions)
            except Exception as exc:
                if reviewed is None:
                    exc.recovery_receipt = replace(receipt, compensation={**saved, "written": written, "revisions": revisions})
                raise
            return WriteReceipt("schedule", before, self.read_versions(order_ids))
