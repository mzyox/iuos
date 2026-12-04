"""Exercise receiver restart and ordering separately from the adapter's retained stream."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from uuid import uuid4

from .evidence import error_reply, require
from .events import check_observations
from .probe_io import probe_request, read_snapshot
from .state import ReceiverState
from .topology import validate_topology
from .validation import validate
from .wire import PLANE_A, PLANE_B, expect, request


def check_registered_target(receiver, adapter, plant, capabilities):
    existing = receiver.state.registrations.get(plant)
    if existing and existing["callback_base_url"].rstrip("/") == adapter:
        require(existing["environment_mode"] == "validation", "PRODUCTION_WRITE_FORBIDDEN 目标已登记为生产态")
        require(existing["declared_capabilities"] == capabilities, "目标的已登记能力与本次健康检查不同")


def isolated_checks(registration, telemetry):
    route = "ingest/telemetry"
    source = telemetry["source_id"]
    packet = {**telemetry, "sequence_no": 2, "event_id": uuid4().hex}
    old = {**packet, "sequence_no": 1, "event_id": uuid4().hex}
    with TemporaryDirectory() as folder:
        path = Path(folder) / "check.db"
        state = ReceiverState(path)
        try:
            require(state.ingest("register", registration)[0] == 200, "自测注册失败")
            status, latest = state.ingest(route, packet)
            require(status == 200 and latest["sequence_gap"]["expected_sequence_no"] == 1, "未记录丢包缺口")
            status, late = state.ingest(route, old)
            require(status == 200 and late["late_ignored"] and late["acked_sequence_no"] == 2, "迟到防倒退失败")
            current = state.overview()["device_states"]
            require(current and all(row["event_id"] == packet["event_id"] for row in current), "设备状态倒退")
            require([r["event_id"] for r in state.journal.history()] == [old["event_id"], packet["event_id"]],
                    "同秒事件未按流内序号处理")
        finally:
            state.journal.close()
        pid = reopened_receipt(path, packet, latest)
        restarted = ReceiverState(path)
        try:
            require(len(restarted.journal.history()) == 2, "独立进程重新入账")
        finally:
            restarted.journal.close()
    return {"source_id": source, "late_ignored": True, "acked_sequence_no": 2,
            "restart_deduplicated": True, "reopened_process_id": pid}


def retained_stream(adapter, registration, captured):
    body = max((b for b, _ in captured), key=lambda b: b["sequence_no"])
    key = {k: body[k] for k in ("source_id", "stream_id")}
    after = body["sequence_no"] - 1
    query = urlencode({**key, "after_sequence_no": after})
    retained = expect(adapter + PLANE_B + "events?" + query, probe=True)["events"]
    require(any(r["route"] == "ingest/telemetry" and r["body"] == body for r in retained),
            "/events 补拉未恢复真实推送的报文")
    require(all(r["body"]["source_id"] == key["source_id"] and r["body"]["stream_id"] == key["stream_id"]
                and r["body"]["sequence_no"] > after for r in retained), "/events 返回非目标流或游标之前的记录")
    # Drop the first actual packet in an isolated receiver and resume from the real adapter.
    replay = ReceiverState(":memory:")
    try:
        replay.ingest("register", registration)
        if after:
            first = body
        else:
            first = {**body, "sequence_no": 2, "event_id": uuid4().hex}
        status, receipt = replay.ingest("ingest/telemetry", first)
        require(status == 200 and receipt["sequence_gap"]["expected_sequence_no"] == 1, "补拉前缺口未识别")
        result = replay.resume(body["plant_namespace"], key["source_id"], key["stream_id"], probe=True)
        require(result["method"] == "events" and result["acked_sequence_no"] >= first["sequence_no"],
                "未能从适配器恢复丢失报文")
        require(any(r["body"] == body for r in replay.journal.history()), "真实事件未入接收器幂等账本")
        return {**result, "recovered_event_id": body["event_id"]}
    finally:
        replay.journal.close()


def push_checks(run):
    check_registered_target(run.receiver, run.adapter, run.plant, run.health["declared_capabilities"])
    status, detail = probe_request(run.adapter, "push-once", {"receiver_url": run.receiver.base_url})
    require(status in (200, 202, 204, 404, 405), f"主动采集返回 {status}，{detail}")
    registration, telemetry, stations = run.receiver.state.pushed(run.plant, run.adapter, run.receiver.push_timeout)
    validate("register", registration)
    for kind, packets in (("telemetry", telemetry), ("station_event", stations)):
        for pushed, _ in packets:
            validate(kind, pushed)
    if run.evidence.declared["scada_telemetry"]["read"]:
        samples = [sample for body, _ in telemetry for sample in body["samples"]]
        if not all(s.get("source") and s.get("evidence_kind", "confirmed") == "confirmed" for s in samples):
            run.evidence.mark("scada_telemetry", "read", "FAIL")
            raise ValueError("SCADA 推送缺少明确来源的实测数据")
    for key in ("environment_mode", "declared_capabilities"):
        require(registration[key] == run.health[key], f"$.{key} 注册与健康声明不同")
    for key in ("planning_model", "plant_timezone", "shift_start"):
        require(registration[key] == run.snapshot["plant"][key], f"$.{key} 注册与快照不同")
    try:
        check_observations(run.snapshot, telemetry, stations)
    except ValueError:
        fresh = read_snapshot(run.adapter)
        require(fresh["plant_namespace"] == run.plant, "复读快照时厂区发生变化")
        validate_topology(fresh)
        check_observations(fresh, telemetry, stations)
    event, receipt = stations[-1]
    url = run.receiver.base_url + PLANE_A + "ingest/station-events"
    replay = expect(url, event, probe=True)
    require(replay == {**receipt, "replayed": True}, "过站事件未重放原回执")
    altered = {**event, "completed_quantity": event["completed_quantity"] + 1}
    error_reply(request(url, altered, probe=True), 409, "IDEMPOTENCY_CONFLICT")
    require(expect(url, event, probe=True) == replay, "相同事件编号的原始回执被篡改")
    run.evidence.receiver["ordered_journal"] = isolated_checks(registration, telemetry[0][0])
    run.evidence.adapter["resumed_stream"] = retained_stream(run.adapter, registration, telemetry)
    run.sequences = {}
    for body, _ in telemetry + stations:
        key = body["stream_id"]
        run.sequences[key] = max(run.sequences.get(key, 0), body["sequence_no"])
    return {"event_id": event["event_id"], "receipt_id": receipt["receipt_id"], "tamper_status": 409,
            "station_events": len(stations), "order_id": event["order_id"], "unit_id": event["unit_id"],
            "operation_id": event["operation_id"], "location": event.get("resource_id") or event.get("buffer_id"),
            "telemetry_samples": sum(len(body["samples"]) for body, _ in telemetry),
            "adapter_name": registration["adapter_name"]}


def reopened_receipt(path, packet, previous):
    """Read the committed journal from a fresh interpreter and prove exactly-once replay."""
    kit = Path(__file__).resolve().parents[1]
    command = [sys.executable, "-S", "-B", "-m", "mock_receiver", "serve", "--port", "0", "--db", str(path)]
    with ThreadPoolExecutor(1) as worker, subprocess.Popen(command, cwd=kit, stdout=subprocess.PIPE,
                                                           stderr=subprocess.PIPE) as process:
        try:
            url = worker.submit(process.stdout.readline).result(timeout=12).decode("ascii").strip()
            require(url.startswith("http://127.0.0.1:"), "独立进程接收器未能启动")
            replay = expect(url + PLANE_A + "ingest/telemetry", packet, probe=True)
            require(replay == {**previous, "replayed": True}, "独立进程未能重放原回执")
            state = expect(url + "/api/mock/state", probe=True)
            require(state["stream_watermarks"][0]["acked_sequence_no"] == 2, "重启后连续水位丢失")
            return process.pid
        finally:
            process.terminate()
            process.wait(8)


