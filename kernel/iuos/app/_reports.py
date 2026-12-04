"""Bounded, session-local projections. Reading never invokes an adapter, Z3, CP-SAT or the twin."""
from collections import deque
from copy import deepcopy
import json
from threading import RLock
from urllib.parse import parse_qsl
from uuid import uuid4

from iuos.domain import canonical_json, sha256_hex
from ._report_details import planning, prescription, robustness


class ReportQueryError(ValueError):
    pass


_IDENTIFIERS = ("report_id", "plant_namespace", "snapshot_id", "plan_id", "run_id", "kind", "order_id")
REPORT_FILTER = {
    "type": "object", "required": [], "additionalProperties": False,
    "properties": {**{k: {"type": "string"} for k in _IDENTIFIERS}, "stale": {"type": "boolean"},
                   "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                   "offset": {"type": "integer", "minimum": 0, "maximum": 1000000}},
}


def parse_query(query):
    try:
        rows = parse_qsl(query, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=12)
        filters = dict(rows)
        if len(rows) != len(filters) or filters.pop("reports", None) != "1":
            raise ReportQueryError()
        for key in ("limit", "offset"):
            if key in filters:
                if not filters[key].isascii() or not filters[key].isdigit():
                    raise ReportQueryError()
                filters[key] = int(filters[key])
        if "stale" in filters:
            filters["stale"] = {"true": True, "false": False}[filters["stale"]]
        return filters
    except (KeyError, ValueError):
        raise ReportQueryError("Invalid report query") from None


def _check(filters, plant):
    bad_id = any(type(v) is not str or not v.strip() or len(v) > 512 for k, v in filters.items() if k in _IDENTIFIERS)
    if (bad_id or filters.keys() - REPORT_FILTER["properties"].keys()
            or filters.get("plant_namespace", plant) != plant or type(filters.get("stale", False)) is not bool):
        raise ReportQueryError("Invalid report scope")
    for key, maximum in (("limit", 20), ("offset", 1000000)):
        if key in filters and (type(filters[key]) is not int or not int(key == "limit") <= filters[key] <= maximum):
            raise ReportQueryError("Invalid report page")


def _redact(value, secret):
    if isinstance(value, str):
        return value.replace(secret, "[redacted]") if secret else value
    if isinstance(value, list):
        return [_redact(v, secret) for v in value]
    if isinstance(value, dict):
        return {_redact(k, secret): _redact(v, secret) for k, v in value.items()}
    return value


def _match(row, filters, orders):
    if any(row.get(k) != v for k, v in filters.items() if k in _IDENTIFIERS and k != "order_id"):
        return False
    if "order_id" in filters and filters["order_id"] not in row["order_ids"]:
        return False
    return orders is None or bool(set(orders).intersection(row["order_ids"]))


def _stale(row, graph, version):
    if graph is None or not row["snapshot_id"] or graph.plant_namespace != row["plant_namespace"]:
        return "no_comparable_cut"
    if row["version_digest"] and row["version_digest"] != version:
        return "revision_changed"
    if (graph.snapshot_id and graph.snapshot_id != row["snapshot_id"]) or (not graph.snapshot_id and row["kind"] != "planning"):
        return "snapshot_changed"
    if graph.consistency == "unverified" or not version or not row["version_digest"]:
        return "unverified_cut"
    return ""


class ReportArchive:
    def __init__(self, capacity=128):
        self._items = deque(maxlen=capacity)
        self._cuts = deque(maxlen=4)
        self._lock = RLock()

    def _add(self, kind, plant, orders, snapshot, version, details, *, plan_id=None, run_id=None):
        report_id = "report-" + uuid4().hex
        row = dict(report_id=report_id, kind=kind, plant_namespace=plant, order_ids=sorted(set(orders)),
                   snapshot_id=snapshot, plan_id=plan_id, run_id=run_id, dispatch_executable=False,
                   version_digest=sha256_hex(version) if version else None)
        # Guard against a single unusually large input displacing the whole report budget.
        if len(canonical_json(details).encode()) > 131072:
            details = dict(status=details["status"], detail_truncated=True)
        with self._lock:
            self._items.append(json.loads(canonical_json(dict(row, **details))))
        return report_id

    def plan(self, graph, plan, wire=None):
        if not plan.feasible and wire is not None:
            with self._lock:
                self._cuts.append(deepcopy(wire))
        return self._add("planning", graph.plant_namespace, plan.order_ids or graph.orders,
                         graph.capture_id, graph.version_tokens, planning(plan), plan_id=plan.plan_id)

    def unsuccessful_cut(self, key):
        with self._lock:
            matches = [w for w in self._cuts if w["snapshot_id"] == key]
            if matches and all(w == matches[0] for w in matches):
                return deepcopy(matches[0])
            if matches:
                raise ValueError("The source identifier is ambiguous")

    def certificate(self, cert):
        with self._lock:
            for row in self._items:
                if row["kind"] == "planning" and row["plan_id"] == cert.plan_id:
                    row["certificate"] = dict(cert_id=cert.cert_id, verified=cert.verified,
                                              verified_at=cert.verified_at, smt_status=cert.smt_status)

    def failure(self, plant, orders, status, *, graph=None, **details):
        return self._add("planning", plant, orders or (graph.orders if graph else ()),
                         graph.capture_id if graph else None, graph.version_tokens if graph else None,
                         dict(status=status, feasible=False, **details))

    def scenario(self, wire, kind, result, *, plan_id=None):
        if kind == "what_if":
            details = dict(status=result["status"], evidence_kind="simulated")
        elif kind == "prescription":
            details = prescription(result)
        elif kind == "robustness":
            details = robustness(result)
        else:
            raise ValueError("Unknown scenario type")
        details["source_version"] = sha256_hex(wire["revisions"])
        return self._add(kind, wire["plant_namespace"], [o["order_id"] for o in wire["orders"]],
                         wire["snapshot_id"], wire["revisions"], details, plan_id=plan_id,
                         run_id=result.get("run_id") or uuid4().hex)

    def page(self, runtime, filters, orders=None):
        plant = runtime.config.plant_namespace
        _check(filters, plant)
        limit, offset = filters.get("limit", 8), filters.get("offset", 0)
        graph = runtime.last_full_snapshot
        version = sha256_hex(graph.version_tokens) if graph and graph.version_tokens else None
        result = []
        with self._lock:
            for row in reversed(self._items):
                if row["plant_namespace"] != plant or not _match(row, filters, orders):
                    continue
                reason = _stale(row, graph, version)
                if "stale" not in filters or filters["stale"] == bool(reason):
                    result.append(dict(row, stale=bool(reason), stale_reason=reason))
            end = offset + limit
            page = dict(schema_version="reports.v1", plant_namespace=plant, total=len(result), offset=offset,
                        retention_limit=self._items.maxlen,
                        limit=limit, next_offset=end if end < len(result) else None,
                        compared_snapshot_id=graph.capture_id if graph else None, items=result[offset:end])
            return _redact(page, runtime.approval_secret)
