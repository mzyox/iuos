"""Write approved, plant-scoped MES assignments to ERPNext dispatch documents."""

from threading import RLock
from urllib.parse import quote

from iuos.domain import AdapterHealth, WriteReceipt, sha256_hex

from iuos.domain.instances import default_instance_id, instance_fields, instance_key

from ._dispatch_sales import sales_orders
from ._dispatch_records import _FIELDS, _IDENTITY, _assignment, _execution, _fields, _versions, normalized_preview, receipt_data
from ._frappe import FrappeClient, id_filter
from ._values import plain_json
from .http_client import AdapterError, OptimisticLockError, ReadBackMismatchError


DOCTYPE = "IUOS Dispatch Execution"
_PATH = "/api/resource/" + quote(DOCTYPE, safe="")
_VISIT_COLUMNS = frozenset(("operation_instance_id", "route_version", "visit_index"))


def _needs_visit_columns(fields):
    return (fields["visit_index"] != 1 or bool(fields["route_version"]) or
            fields["operation_instance_id"] != default_instance_id(fields["operation_id"], fields["unit_id"]))


class ERPNextDispatchAdapter:
    tracks_window = True

    def __init__(self, base_url, api_key="", api_secret="", site_host="frontend", *, plant_namespace, transport=None):
        if not plant_namespace or not plant_namespace.strip():
            raise ValueError("MES dispatch requires a plant_namespace")
        self._plant = plant_namespace
        self._erp = FrappeClient(base_url, api_key, api_secret, site_host, transport)
        self._lock = RLock()
        self._legacy_schema = None

    def _list(self, fields, order_ids):
        filters = (("plant_namespace", "=", self._plant), *id_filter("order_id", order_ids))
        try:
            yield from self._erp.list(DOCTYPE, fields, filters)
        except AdapterError as exc:
            if exc.status == 404:
                raise AdapterError(f"ERPNext 缺少 {DOCTYPE}，请运行 industrial.ps1 -Action Seed", status=404) from exc
            raise

    def health(self):
        try:
            next(self._list(("name",), None), None)
        except AdapterError as exc:
            return AdapterHealth(False, str(exc))
        return AdapterHealth(True)

    def _rows(self, orders):
        if orders is not None and not orders:
            return {}
        rows = {}
        for row in self._read_rows(orders):
            self._validate(row["name"], row)
            if orders is not None and row["order_id"] not in orders:
                raise AdapterError("ERPNext returned a dispatch record outside the requested orders")
            rows[row["name"]] = row
        return rows

    def _read_rows(self, orders):
        fields = ("name", "modified", *_FIELDS)
        if not self._legacy_schema:
            try:
                rows = tuple(self._list(fields, orders))
                self._legacy_schema = False
                return rows
            except AdapterError as exc:
                if exc.status not in (403, 417):
                    raise
                columns = self._erp.document("GET", "DocType", DOCTYPE)["fields"]
                if any(row["fieldname"] in _VISIT_COLUMNS for row in columns):
                    raise
                self._legacy_schema = True
        return self._list(tuple(key for key in fields if key not in _VISIT_COLUMNS), orders)

    def validate_instances(self, records):
        """Check the MES schema before writing the corresponding APS assignments."""
        if not any(_needs_visit_columns(dict(operation_id=r.operation_id, **instance_fields(r))) for r in records):
            return
        with self._lock:
            if self._legacy_schema is None:
                self._rows(tuple(sorted({r.order_id for r in records})))
            if self._legacy_schema:
                raise AdapterError("ERPNext dispatch schema cannot store this operation instance", status=422)

    def _native_fields(self, fields):
        if not self._legacy_schema:
            return fields
        if _needs_visit_columns(fields):
            raise AdapterError("ERPNext dispatch schema cannot store this operation instance")
        return {k: v for k, v in fields.items() if k not in _VISIT_COLUMNS}

    def _validate(self, name, row):
        if (row["plant_namespace"] != self._plant or not row.get("modified") or row["name"] != name or
                row["dispatch_key"] != name or sha256_hex((self._plant, row["execution_id"])) != name):
            raise OptimisticLockError(f"ERPNext dispatch {name} identity or plant changed")

    def _get(self, name):
        try:
            row = self._erp.document("GET", DOCTYPE, name)
        except AdapterError as exc:
            if exc.status == 404:
                return None
            raise
        self._validate(name, row)
        return row

    def read_executions(self, order_ids=None):
        return tuple(_execution(row) for row in self._rows(order_ids).values())

    def read_versions(self, order_ids):
        return _versions(self._rows(order_ids), order_ids)

    def read_snapshot(self, order_ids):
        if not order_ids:
            return (), {}
        rows = self._rows(None)
        wanted = set(order_ids)
        scoped = {key: row for key, row in rows.items() if row["order_id"] in wanted}
        return tuple(_execution(row) for row in rows.values()), _versions(scoped, wanted)

    def _prepare(self, records, expected):
        orders = tuple(sorted({row.order_id for row in records}))
        rows = self._rows(orders)
        versions = _versions(rows, orders)
        if versions != expected:
            raise OptimisticLockError("ERPNext dispatch versions changed")
        sales = sales_orders(self._erp, self._plant, orders) if orders else {}
        original, intended = {}, {}
        for record in records:
            name = sha256_hex((self._plant, record.execution_id))
            old = _fields(rows.get(name))
            link = old["sales_order"] if old else sales.get(record.order_id, "")
            fields = _assignment(record, self._plant, link)
            self._native_fields(fields)
            if name in original or old and any(old[key] != fields[key] for key in _IDENTITY):
                raise AdapterError(f"ERPNext dispatch identifier conflict for {record.execution_id}")
            if old and (old["state"], old["completed_quantity"]) != (record.state, record.completed_quantity):
                raise AdapterError(f"MES progress changed for {record.execution_id}")
            if old and _execution(old).assignment_locked() and old != fields:
                raise OptimisticLockError(f"已开工工序的实绩和派工不可覆盖：{record.execution_id}")
            original[name], intended[name] = old, fields
        planned = {instance_key(record): record.execution_id for record in records}
        if len(planned) != len(records):
            raise AdapterError("Duplicate operation instance in ERPNext dispatch request")
        for name, old in rows.items():
            existing = _execution(old)
            key = instance_key(existing)
            if key in planned and planned[key] != existing.execution_id:
                raise AdapterError(f"ERPNext visit {key} already belongs to {existing.execution_id}")
            if key not in planned and not existing.assignment_locked():
                original[name], intended[name] = _fields(old), None
        return rows, WriteReceipt("execution", versions, {}, {"original": original, "intended": intended})

    def prepare_write(self, records, expected_versions):
        with self._lock:
            return self._prepare(records, expected_versions)[1]

    def _save(self, name, fields, old):
        fields = self._native_fields(fields)
        try:
            if old is None:
                return self._erp.request("POST", _PATH, body=fields)["data"]
            return self._erp.document("PUT", DOCTYPE, name, {**fields, "modified": old["modified"]})
        except AdapterError as exc:
            if exc.status == 409 or (old is not None and exc.status == 417 and
                                     (self._get(name) or {}).get("modified") != old["modified"]):
                raise OptimisticLockError(f"ERPNext dispatch {name} changed before write") from exc
            raise

    def _delete(self, name, expected):
        current = self._get(name)
        if current is None or current["modified"] != expected["modified"] or _fields(current) != _fields(expected):
            raise OptimisticLockError(f"ERPNext dispatch {name} changed before deletion")
        if _execution(current).assignment_locked():
            raise OptimisticLockError(f"已开工工序不可删除：{current['execution_id']}")
        try:
            result = self._erp.request("POST", "/api/method/iuos_mes.api.delete_scheduled", body={
                "name": name, "plant_namespace": self._plant, "modified": expected["modified"],
            })
        except AdapterError as exc:
            if exc.status == 409:
                raise OptimisticLockError(f"ERPNext dispatch {name} changed before deletion") from exc
            raise
        if result.get("message") != {"name": name}:
            raise ReadBackMismatchError(f"ERPNext dispatch {name} deletion acknowledgement missing")
        if self._get(name) is not None:
            raise ReadBackMismatchError(f"ERPNext dispatch {name} deletion read-back differs")

    def write_executions(self, records, expected_versions):
        with self._lock:
            rows, prepared = self._prepare(records, expected_versions)
            data = plain_json(prepared.compensation)
            intended, original = data["intended"], data["original"]
            attempted, written, revisions = {}, {}, {}
            try:
                for name, fields in intended.items():
                    if fields == original[name]:
                        continue
                    attempted[name] = original[name]
                    try:
                        if fields is None:
                            self._delete(name, rows[name])
                            written[name], revisions[name] = None, None
                            continue
                        saved = self._save(name, fields, rows.get(name))
                    except OptimisticLockError:
                        attempted.pop(name)
                        raise
                    if not saved or saved.get("name") != name or not saved.get("modified"):
                        raise ReadBackMismatchError(f"ERPNext dispatch {name} write acknowledgement missing")
                    self._validate(name, saved)
                    written[name], revisions[name] = _fields(saved), saved["modified"]
                    if written[name] != fields:
                        raise ReadBackMismatchError(f"ERPNext dispatch {name} write differs from request")
                after = self._rows(expected_versions.keys())
                deleted = {key for key, value in intended.items() if value is None}
                matches = set(after) == (set(rows) | set(intended)) - deleted and all(
                    after[name]["modified"] == revisions.get(name, rows.get(name, {}).get("modified"))
                    for name in after)
                if not matches or any(_fields(after.get(name)) != fields for name, fields in intended.items()):
                    raise ReadBackMismatchError("ERPNext dispatch records differ after write")
            except Exception as exc:
                saved = {"original": attempted, "intended": {k: intended[k] for k in attempted},
                         "written": written, "revisions": revisions}
                try:
                    self._restore(saved)
                except Exception as recovery:
                    exc.add_note(f"ERPNext dispatch rollback failed: {recovery}")
                    exc.recovery_required = True
                    exc.recovery_receipt = WriteReceipt("execution", prepared.before_versions, {}, saved)
                raise
            saved = {"original": attempted, "intended": {k: intended[k] for k in attempted},
                     "written": written, "revisions": revisions}
            return WriteReceipt("execution", prepared.before_versions, _versions(after, expected_versions), saved)

    def _restore_one(self, name, prior, data):
        row = self._get(name)
        current = _fields(row)
        if current == prior:
            return
        if (name not in data["written"] or current != data["written"][name] or
                (row is not None and (row["modified"] != data["revisions"].get(name) or _execution(row).assignment_locked()))):
            raise OptimisticLockError(f"ERPNext dispatch {name} changed before compensation")
        if prior is None:
            self._delete(name, row)
        else:
            saved = self._save(name, prior, row)
            if saved and saved.get("name") == name and saved.get("modified"):
                data["written"][name], data["revisions"][name] = _fields(saved), saved["modified"]
        if _fields(self._get(name)) != prior:
            raise ReadBackMismatchError(f"ERPNext dispatch {name} compensation read-back differs")

    def _restore(self, data):
        errors = []
        for name, prior in reversed(tuple(data["original"].items())):
            try:
                self._restore_one(name, prior, data)
            except Exception as exc:
                errors.append(exc)
        if errors:
            for error in errors[1:]:
                errors[0].add_note(str(error))
            raise errors[0]

    def recovery_preview(self, receipt):
        saved = receipt_data(receipt.compensation)
        preview = {}
        with self._lock:
            for name, prior in saved["original"].items():
                row = self._get(name)
                intended = saved["intended"][name]
                evidence = intended or prior
                if evidence["order_id"] not in receipt.before_versions or evidence["plant_namespace"] != self._plant:
                    raise OptimisticLockError("ERPNext dispatch recovery scope differs")
                if (row is None and prior is not None and intended is not None or
                        row is not None and any(_fields(row)[key] != evidence[key] for key in _IDENTITY) or
                        row is not None and _execution(row).assignment_locked() and _fields(row) != prior):
                    raise OptimisticLockError(f"ERPNext dispatch {name} removed or belongs to another operation")
                preview[name] = {"current": _fields(row), "revision": row["modified"] if row else None,
                                 "restore": plain_json(prior)}
            return preview

    def compensate(self, receipt, *, reviewed=None):
        with self._lock:
            orders = tuple(receipt.before_versions)
            before = self.read_versions(orders)
            data = receipt_data(receipt.compensation)
            if reviewed is not None:
                current = self.recovery_preview(receipt)
                if current != normalized_preview(reviewed):
                    raise OptimisticLockError("ERPNext dispatch records changed after the recovery review")
                data["written"] = {key: row["current"] for key, row in current.items()}
                data["revisions"] = {key: row["revision"] for key, row in current.items()}
            try:
                self._restore(data)
            except Exception as exc:
                exc.recovery_receipt = WriteReceipt("execution", receipt.before_versions, receipt.after_versions, data)
                raise
            return WriteReceipt("execution", before, self.read_versions(orders))
