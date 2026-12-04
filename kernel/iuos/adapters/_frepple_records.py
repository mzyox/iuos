"""Canonical frePPLe write evidence and per-order revision digests."""

from base64 import urlsafe_b64decode, urlsafe_b64encode
import json

from decimal import Decimal, InvalidOperation

from iuos.domain import sha256_hex
from ._values import timestamp
from .http_client import AdapterError


_VISIT_REFERENCE = "~iuos2~"
_QUANTITY_REFERENCE = _VISIT_REFERENCE + "q~"


def allocation_reference(row, *, unit_quantity=False):
    """frePPLe's reference is writable. Its operation FK must keep the routing definition."""
    if (row.operation_instance_id == row.operation_id and not row.unit_id and row.visit_index == 1
            and not row.route_version and not row.allocation_id.startswith((_VISIT_REFERENCE, _QUANTITY_REFERENCE))):
        return row.allocation_id
    values = [row.allocation_id, row.operation_instance_id, row.unit_id, row.visit_index, row.route_version]
    encoded = json.dumps(values, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    prefix = _QUANTITY_REFERENCE if unit_quantity else _VISIT_REFERENCE
    return prefix + urlsafe_b64encode(encoded).rstrip(b"=").decode("ascii")


def has_unit_quantity(reference):
    """An identified discrete unit carries an explicit allocation quantity through a native read."""
    return reference.startswith(_QUANTITY_REFERENCE)


def decode_reference(reference):
    if not reference.startswith((_VISIT_REFERENCE, _QUANTITY_REFERENCE)):
        return reference, {}
    prefix = _QUANTITY_REFERENCE if has_unit_quantity(reference) else _VISIT_REFERENCE
    encoded = reference[len(prefix):]
    try:
        data = json.loads(urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        ident, instance, unit, visit, version = data
        if not all(isinstance(v, str) for v in (ident, instance, unit, version)) or type(visit) is not int or visit < 1:
            raise ValueError("Malformed instance identity")
    except (UnicodeError, ValueError, TypeError) as exc:
        raise AdapterError(f"Malformed frePPLe instance reference {reference}") from exc
    return ident, dict(operation_instance_id=instance, unit_id=unit, visit_index=visit, route_version=version)


def _writable(row):
    keys = ("reference", "source", "operation", "status", "quantity", "quantity_completed",
            "startdate", "enddate", "owner", "batch", "demand")
    data = {key: row[key] for key in keys if key in row}
    data["resources"] = sorted(row.get("resources", ()), key=lambda resource: resource["resource"])
    return data


def _same_fields(left, right):
    """Compare writable values across REST responses, grid writes and GET."""
    if left is None or right is None:
        return left is right

    def comparable(row):
        values = dict(row)
        for key in ("owner", "batch", "demand"):
            if values.get(key) in (None, ""):
                values.pop(key, None)
        for key in ("startdate", "enddate"):
            if values.get(key) is not None:
                values[key] = timestamp(values[key])
        for key in ("quantity", "quantity_completed"):
            values[key] = Decimal(str(values.get(key) or 0))
        links = []
        for link in values.get("resources", ()):
            fields = {key: value for key, value in link.items() if key not in ("id", "operationplan")}
            fields["quantity"] = Decimal(str(fields.get("quantity", 1)))
            links.append(fields)
        values["resources"] = sorted(links, key=lambda entry: entry["resource"])
        return values

    try:
        return comparable(left) == comparable(right)
    except (InvalidOperation, KeyError, ValueError, TypeError):
        return False


def _record_reply(key, saved, requested, written, revisions):
    acknowledged = isinstance(saved, dict) and saved.get("reference") == key
    written[key] = _writable({**requested, **saved} if acknowledged else requested)
    if acknowledged and saved.get("lastmodified") is not None:
        revisions[key] = saved["lastmodified"]
    else:
        revisions.pop(key, None)


def _version_row(row):
    if row is not None:
        return (row.get("lastmodified"), _writable(row))


def _versions(rows, order_ids, prefix=""):
    versions = {order: [] for order in order_ids}
    for key, row in rows.items():
        versions[row["source"].removeprefix(prefix)].append((key, _version_row(row)))
    return {order: sha256_hex(sorted(tokens)) for order, tokens in versions.items()}

def _quantity(value):
    try:
        number = Decimal(str(value))
        if number.is_finite() and number >= 1 and number == number.to_integral_value():
            return int(number)
    except (ValueError, InvalidOperation):
        pass
    raise AdapterError("frePPLe requires a positive whole quantity for each allocation")
