"""Resume a registered adapter's stream without turning a transient error into a baseline."""

from urllib.parse import urlencode

from .topology import validate_topology
from .validation import validate
from .wire import PLANE_B, expect, request


def resume(state, plant, source, stream, *, probe=False):
    key = plant, source, stream
    for name in key:
        if not isinstance(name, str) or not name:
            raise ValueError("补拉须指定厂区、数据源与流编号")
    with state.changed:
        if plant not in state.registrations:
            raise ValueError("补拉前须注册厂区")
        callback = state.registrations[plant]["callback_base_url"].rstrip("/")
        if callback != state.adapter_url:
            raise ValueError("请先选择该厂区的适配器")
    prefix = callback + PLANE_B
    target = state.journal.open_until(key)
    acked, _ = state.journal.offset(key)
    method = "events"
    while target is not None and acked < target:
        query = urlencode({"source_id": source, "stream_id": stream, "after_sequence_no": acked})
        status, payload = request(prefix + "events?" + query, probe=probe)
        if status == 410:
            snapshot = expect(prefix + "snapshot?bypass_cache=true", probe=probe)
            validate("snapshot", snapshot)
            validate_topology(snapshot)
            acked = state.journal.rebase(key, snapshot)
            method = "snapshot"
            break
        if status != 200 or not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
            raise ValueError(f"无法补拉事件流，HTTP {status}")
        for record in payload["events"]:
            accept_record(state, key, record)
        after, _ = state.journal.offset(key)
        if after <= acked:
            raise ValueError("补拉返回的事件未覆盖下一连续序号，缺口保持开放")
        acked = after
    state.emit("stream", **state.journal.overview())
    return {"source_id": source, "stream_id": stream, "method": method, "acked_sequence_no": acked}


def accept_record(state, key, record):
    routes = ("ingest/telemetry", "ingest/station-events", "ingest/domain-events")
    if not isinstance(record, dict) or record.get("route") not in routes or not isinstance(record.get("body"), dict):
        raise ValueError("补拉事件缺少端点或正文")
    body = record["body"]
    if tuple(body.get(k) for k in ("plant_namespace", "source_id", "stream_id")) != key:
        raise ValueError("补拉的事件来自其他厂区、来源或流")
    status, result = state.ingest(record["route"], body)
    if status != 200:
        raise ValueError(f"补拉事件拒收，HTTP {status} {result}")
