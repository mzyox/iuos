"""Conformance declarations and independently attributable observations."""

from contextlib import contextmanager

from .validation import validate
from .wire import digest


DOMAINS = {"erp_order": ("order", "orders"), "capp_process": ("process", "processes"),
           "wms_inventory": ("inventory", "materials"), "aps_schedule": ("schedule", "schedules"),
           "mes_execution": ("execution", "executions"), "scada_telemetry": ("telemetry", "telemetry"),
           "plc_control": ("control", "control")}
ACTIONS = ("read", "write", "version_conflict", "compensate")
NOTICE = ("六关通过代表已声明能力满足南向协议 v1 符合性要求。正式投产仍须完成联合集成、"
          "现场数据质量、性能与生产授权验收。certificate_sha256 用于内容完整性核对。")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def error_reply(actual, expected_status, code):
    status, value = actual
    require(status == expected_status, f"预期 {expected_status} {code}，实际为 {status} {value}")
    validate("error", value)
    error = value["error"]
    require(error["code"] == code, f"错误码应为 {code}，实际为 {error['code']}")
    return error


def initial_matrix():
    return {domain: dict.fromkeys(ACTIONS, "NOT_TESTED") for domain in DOMAINS}


class Evidence:
    def __init__(self):
        self.matrix = initial_matrix()
        self.declared = {}
        self.environment = None
        self.receiver = {}
        self.adapter = {}
        self.live = {}
        self.writes = {}

    def configure(self, health):
        self.environment = health.get("environment_mode")
        declarations = health.get("declared_capabilities", {})
        for domain in DOMAINS:
            for action in ACTIONS:
                supported = declarations.get(domain, {}).get(action)
                require(type(supported) is bool, f"$.declared_capabilities.{domain}.{action} 缺少布尔声明")
                self.matrix[domain][action] = "NOT_TESTED" if supported else "NOT_SUPPORTED"
        self.declared = declarations

    def mark(self, domain, action, status):
        if self.declared[domain][action]:
            self.matrix[domain][action] = status

    def record_reads(self, view, health):
        for domain, (port, field) in DOMAINS.items():
            if not self.declared[domain]["read"]:
                continue
            self.mark(domain, "read", "FAIL")
            require(health["domains"].get(port, {}).get("ready") is True, f"{domain} 读取端口未就绪")
            value = view[field]
            if field == "materials":
                counts = {key: len(value[key]) for key in ("supplies", "requirements")}
                count = sum(counts.values())
            else:
                count = len(value["operations"] if field == "processes" else value)
            if field in ("orders", "processes", "telemetry", "control"):
                require(count > 0, f"$.{field} 未观察到已声明域的业务数据")
            if field == "telemetry":
                require(all(row.get("source") and row.get("evidence_kind", "confirmed") == "confirmed"
                            for row in value), "SCADA 读取缺少明确来源的实测遥测")
            self.live[domain] = {"snapshot_id": view["snapshot_id"], "records": count,
                                 "sha256": digest(value), "source": health["domains"][port].get("source")}
            if field == "telemetry":
                self.live[domain]["sources"] = sorted({r["source"] for r in value})
            if field == "materials":
                self.live[domain]["record_counts"] = counts
            self.live[domain]["data_origin"] = health.get("data_origin", "unspecified")
            self.mark(domain, "read", "PASS")

    def report(self, result):
        complete = bool(self.declared) and all(cell in ("PASS", "NOT_SUPPORTED")
                        for row in self.matrix.values() for cell in row.values())
        passed = complete and all(row["status"] == "PASS" for row in result["gates"])
        result.update(commitment_notice=NOTICE, conformance_passed=passed, passed=passed,
                      declared_capabilities=self.declared, capability_matrix=self.matrix,
                      environment_mode=self.environment, receiver_self_check=self.receiver,
                      adapter_conformance=self.adapter, live_business_data_evidence=self.live,
                      write_and_recovery_evidence=self.writes)
        if passed:
            result["certificate_sha256"] = digest(result)
            result["sha256"] = digest(result)  # Retain the v1.0 report integrity field.
        return result


@contextmanager
def observe(witness, kind, **context):
    require(callable(witness), f"NOT_TESTED 缺少本地独立验证驱动 {kind}")
    with witness(kind, context) as proof:
        yield proof
    require(isinstance(proof, dict) and proof.get("observed") is True, f"NOT_TESTED 未见证 {kind}")
