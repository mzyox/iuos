"""Six validation gates with separate receiver, adapter, business and recovery evidence."""

from copy import deepcopy
from datetime import UTC, datetime
from time import monotonic
from uuid import uuid4

from .evidence import Evidence, error_reply, require
from .probe_events import check_registered_target, push_checks
from .probe_io import probe_request, read_snapshot, validation_health
from .topology import validate_topology
from .transaction import TransactionProbe
from .validation import ValidationError, validate, validation_mode
from .wire import PLANE_A, PLANE_B, base_url, expect, request


GATES = ("Schema 与秒级时钟", "拓扑与编码闭合", "遥测与过站幂等",
         "强一致读取与版本", "回写、回读与乐观锁", "逆序补偿与基线恢复")


def now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def negative_topology(view):
    tests = []
    cycle = deepcopy(view)
    op = cycle["processes"]["operations"][0]
    op["predecessor_ids"].append(op["operation_id"])
    tests.append(("cycle", cycle))
    if view["buffers"]:
        capacity = deepcopy(view)
        buf = capacity["buffers"][0]
        buf["capacity"] = 0
        buf.update(occupants=[view["units"][0]["unit_id"]], occupancy=1)
        tests.append(("capacity", capacity))
    broken = deepcopy(view)
    broken["assemblies"] = [{"parent_unit_id": uuid4().hex, "operation_id": op["operation_id"], "slots": [],
                             "kitting_ready": False}]
    tests.append(("assembly_reference", broken))
    paths = {}
    for kind, invalid in tests:
        try:
            validate_topology(invalid)
        except ValidationError as error:
            paths[kind] = error.path
        else:
            raise ValueError(f"接收器未识别拓扑异常 {kind}")
    return paths


class GateRun:
    def __init__(self, adapter_url, receiver, witness):
        self.adapter = base_url(adapter_url)
        self.receiver = receiver
        self.started_at = now()
        self.evidence = Evidence()
        self.probe = TransactionProbe(self.adapter, self.evidence, witness)

    def schema(self):
        self.health = expect(self.adapter + PLANE_B + "health", probe=True)
        validate("health", self.health)
        self.evidence.configure(self.health)
        self.snapshot = read_snapshot(self.adapter)
        self.plant = self.snapshot["plant_namespace"]
        require(self.plant == self.health["plant_namespace"] == self.snapshot["plant"]["plant_namespace"],
                "$.plant_namespace 健康检查与快照不属于同一厂区")
        clock = now()
        sample = {"resource_id": "schema-probe", "state": "idle", "cycle_elapsed_s": 0,
                  "metrics": {}, "alarm_code": "", "observed_at": clock}
        envelope = dict(protocol_version="1.0", schema_version="1.0", plant_namespace=self.plant,
                        source_id="self-check", stream_id="clock", sequence_no=1, occurred_at=clock,
                        event_id=str(uuid4()))
        endpoint = self.receiver.base_url + PLANE_A + "ingest/telemetry"
        checks = [(dict(envelope, samples=[dict(sample, observed_at=t)]), "$.samples[0].observed_at")
                  for t in ("2026-01-01T08:00:00", "2026-02-30T08:00:00Z", None)]
        checks += [(dict(envelope, samples=[sample], protocol_version="0"), "$.protocol_version"),
                   (dict(envelope, samples=[sample], sequence_no=True), "$.sequence_no")]
        for body, path in checks:
            problem = error_reply(request(endpoint, body, probe=True), 422, "SCHEMA_INVALID")
            require(problem["field_path"] == path, f"422 未定位到 {path}")
        self.evidence.receiver["schema_rejections"] = [path for _, path in checks]
        return {"plant_namespace": self.plant, "schema_version": "1.0", "negative_status": 422}

    def topology(self):
        validate_topology(self.snapshot)
        self.evidence.receiver["topology_rejections"] = negative_topology(self.snapshot)
        self.evidence.record_reads(self.snapshot, self.health)
        return {key: len(self.snapshot[key]) for key in ("resources", "buffers", "units", "orders", "assemblies")}

    def consistency(self):
        result = self.probe.consistency()
        for stream, number in self.sequences.items():
            require(result["event_watermarks"].get(stream, -1) >= number, f"流 {stream} 的快照水位未覆盖实收事件")
        self.evidence.adapter["consistent_snapshot"] = result
        return result

    def execute(self):
        checks = (self.schema, self.topology, lambda: push_checks(self), self.consistency,
                  self.probe.write, self.probe.restore)
        gates = []
        failed = False
        for number, check in enumerate(checks, 1):
            started = monotonic()
            status, evidence = "SKIP", "前序验收失败"
            try:
                if not failed:
                    self.receiver.state.emit("gate", gate=number, name=GATES[number - 1], status="RUNNING")
                    evidence = check()
                    status = "PASS"
            except Exception as exc:
                status, evidence, failed = "FAIL", str(exc), True
            row = {"gate": number, "name": GATES[number - 1], "status": status,
                   "duration_ms": round((monotonic() - started) * 1000), "evidence": evidence}
            gates.append(row)
            self.receiver.state.emit("gate", **row)
        if self.probe.pending or self.probe.uncertain:
            try:
                self.evidence.writes["cleanup"] = self.probe.cleanup()
            except Exception as exc:
                self.evidence.writes["outstanding_recovery"] = {
                    "error": str(exc), "receipt_ids": [r["receipt_id"] for _, r in self.probe.pending],
                    "uncertain_keys": sorted(self.probe.uncertain)}
        return self.evidence.report({"protocol_version": "1.0", "schema_version": "1.0",
                "adapter_url": self.adapter, "plant_namespace": getattr(self, "plant", None),
                "started_at": self.started_at, "finished_at": now(), "gates": gates})


class RunnerBusy(ValueError):
    pass


def run_conformance(adapter_url, receiver, *, witness=None, strict_unknown_fields=None):
    state = receiver.state
    if not state.run_lock.acquire(blocking=False):
        raise RunnerBusy("已有验收或模拟派工正在运行")
    try:
        state.select(adapter_url)
        state.report = None
        state.emit("start", run_id=str(uuid4()))
        run = GateRun(adapter_url, receiver, witness or getattr(receiver, "witness", None))
        strict = getattr(state, "strict_unknown_fields", False) if strict_unknown_fields is None else strict_unknown_fields
        with validation_mode(strict), state.capture_pushes(run.adapter, strict_unknown_fields=strict):
            try:
                result = run.execute()
            except BaseException:
                if run.probe.pending or run.probe.uncertain:
                    try:
                        run.probe.cleanup()
                    except Exception as error:
                        state.emit("recovery", message=str(error), uncertain_keys=sorted(run.probe.uncertain),
                                   receipt_ids=[r["receipt_id"] for _, r in run.probe.pending])
                raise
        state.report = result
        state.emit("done", passed=result["passed"], report=result)
        return result
    finally:
        state.run_lock.release()


def dispatch_probe(adapter_url, receiver, *, strict_unknown_fields=None):
    state = receiver.state
    if not state.run_lock.acquire(blocking=False):
        raise RunnerBusy("已有验收或模拟派工正在运行")
    probe = TransactionProbe(base_url(adapter_url), witness=getattr(receiver, "witness", None))
    try:
        strict = getattr(state, "strict_unknown_fields", False) if strict_unknown_fields is None else strict_unknown_fields
        with validation_mode(strict), state.capture_pushes(probe.adapter, strict_unknown_fields=strict):
            health = validation_health(probe.adapter)
            plant, declared = health["plant_namespace"], health["declared_capabilities"]
            check_registered_target(receiver, probe.adapter, plant, declared)
            probe_request(probe.adapter, "push-once", {"receiver_url": receiver.base_url})
            registration, _, _ = state.pushed(plant, probe.adapter, receiver.push_timeout)
            require(registration["environment_mode"] == "validation", "PRODUCTION_WRITE_FORBIDDEN 注册模式为生产")
            require(registration["declared_capabilities"] == declared, "注册与健康声明不同")
            probe.consistency()
            evidence = probe.write()
            restored = probe.restore()
        return {"write": evidence, "compensation": restored}
    finally:
        try:
            if probe.pending or probe.uncertain:
                probe.cleanup()
        finally:
            state.run_lock.release()
