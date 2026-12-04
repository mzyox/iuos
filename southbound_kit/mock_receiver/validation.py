"""Validate versioned wire objects using the bundled JSON Schema. No network access."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from functools import lru_cache
import json
import math
from pathlib import Path
import re

from .extensions import unknown_fields
from .wire import base_url


_STRICT = ContextVar("strict_unknown_fields", default=False)


@contextmanager
def validation_mode(strict):
    if type(strict) is not bool:
        raise ValueError("strict_unknown_fields 必须为布尔值")
    token = _STRICT.set(strict)
    try:
        yield
    finally:
        _STRICT.reset(token)


class ValidationError(ValueError):
    def __init__(self, path, message):
        self.path = path
        self.message = message
        super().__init__(f"{path} {message}")


_VERSION = ContextVar("wire_version", default="1.0")


def _definitions():
    return _schema(_VERSION.get())


@lru_cache(maxsize=2)
def _schema(version):
    path = Path(__file__).resolve().parent.parent / "schemas" / ("protocol_v1_1.json" if version == "1.1" else "protocol_v1.json")
    return json.loads(path.read_text(encoding="utf-8"))["$defs"]


def field_path(path, key):
    if re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", key):
        return f"{path}.{key}"
    return f"{path}[{json.dumps(key, ensure_ascii=False)}]"


_TYPES = {
    "array": (list,), "boolean": (bool,), "object": (dict,), "integer": (int,),
    "number": (float, int), "string": (str,), "null": (type(None),),
}
_TYPE_NAMES = {
    "array": "数组", "boolean": "布尔值", "object": "对象", "integer": "整数",
    "number": "数值", "string": "字符串", "null": "空值",
}


def _accepts(value, schema, path):
    try:
        _check(value, schema, path)
    except ValidationError:
        return False
    return True


def _branch(value, schema, path):
    for part in schema.get("allOf", ()):
        _check(value, part, path)
    if "anyOf" in schema and not any(_accepts(value, s, path) for s in schema["anyOf"]):
        fields = [key for s in schema["anyOf"] for key in s.get("required", ())]
        raise ValidationError(path, "至少应提供其中一项 " + "、".join(fields))
    if "if" in schema:
        branch = "then" if _accepts(value, schema["if"], path) else "else"
        _check(value, schema.get(branch, {}), path)
    if "not" in schema and _accepts(value, schema["not"], path):
        keys = schema["not"].get("required", ())
        raise ValidationError(field_path(path, keys[0]) if keys else path, "此类报文不允许该字段")


def _object(value, schema, path):
    if len(value) < schema.get("minProperties", 0):
        raise ValidationError(path, "对象缺少成员")
    for key in schema.get("required", ()):
        if key not in value:
            raise ValidationError(field_path(path, key), "缺少必填字段")
    for key, child in value.items():
        child_path = field_path(path, key)
        if "propertyNames" in schema:
            _check(key, schema["propertyNames"], child_path)
        part = schema.get("properties", {}).get(key, schema.get("additionalProperties"))
        if part is False:
            raise ValidationError(child_path, "未声明的字段")
        if isinstance(part, dict):
            _check(child, part, child_path)


def _array(value, schema, path):
    if "maxItems" in schema and len(value) > schema["maxItems"]:
        raise ValidationError(path, "数组条目过多")
    if len(value) < schema.get("minItems", 0):
        raise ValidationError(path, "数组条目不足")
    seen = set()
    for index, child in enumerate(value):
        child_path = f"{path}[{index}]"
        if "items" in schema:
            _check(child, schema["items"], child_path)
        if schema.get("uniqueItems"):
            token = json.dumps(child, sort_keys=True, ensure_ascii=False)
            if token in seen:
                raise ValidationError(child_path, "数组含有重复标识")
            seen.add(token)


def _text(value, schema, path):
    if len(value) < schema.get("minLength", 0):
        raise ValidationError(path, "字符串不能为空")
    if "pattern" in schema and re.search(schema["pattern"], value) is None:
        message = "时间须为带 UTC 偏移的 ISO-8601 整秒" if schema.get("format") == "date-time" else "字符串格式错误"
        raise ValidationError(path, message)
    if schema.get("format") == "date-time":
        try:
            datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValidationError(path, "日期或时间无效") from exc
    if schema.get("format") == "uri":
        try:
            base_url(value)
        except ValueError as exc:
            raise ValidationError(path, "需要有效的 HTTP(S) 基址，不能内嵌凭据、查询参数或片段") from exc


def _check(value, schema, path):
    if "$ref" in schema:
        _check(value, _definitions()[schema["$ref"].removeprefix("#/$defs/")], path)
    types = schema.get("type", [])
    types = [types] if isinstance(types, str) else types
    if types and not any(type(value) in _TYPES[t] for t in types):
        raise ValidationError(path, "类型应为" + "或".join(_TYPE_NAMES[t] for t in types))
    if "const" in schema and (value != schema["const"] or type(value) is not type(schema["const"])):
        raise ValidationError(path, "字段与规定值不符")
    if "enum" in schema and value not in schema["enum"]:
        raise ValidationError(path, "字段必须选自 " + "、".join(schema["enum"]))
    if "minimum" in schema and type(value) in (int, float) and value < schema["minimum"]:
        raise ValidationError(path, f"必须大于等于 {schema['minimum']}")
    if isinstance(value, str):
        _text(value, schema, path)
    elif isinstance(value, list):
        _array(value, schema, path)
    elif isinstance(value, dict):
        _object(value, schema, path)
    _branch(value, schema, path)


def _finite(value, path):
    # JSON forbids NaN and infinities, including in vendor extensions.
    if isinstance(value, dict):
        for key, child in value.items():
            _finite(child, field_path(path, key))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _finite(child, f"{path}[{index}]")
    elif type(value) is float and not math.isfinite(value):
        raise ValidationError(path, "数值必须有限")


def _interval(row, path):
    if datetime.fromisoformat(row["ends_at"]) <= datetime.fromisoformat(row["starts_at"]):
        raise ValidationError(path + ".ends_at", "排程结束须晚于开始")


def _calendar(snapshot):
    if datetime.fromisoformat(snapshot["as_of"]) > datetime.fromisoformat(snapshot["captured_at"]):
        raise ValidationError("$.as_of", "快照切面晚于采集完成时间")
    origin = datetime.fromisoformat(snapshot["plant"]["shift_start"])
    for rows, path, field in ((snapshot["orders"], "$.orders", "due"),
                              (snapshot["materials"]["supplies"], "$.materials.supplies", "available")):
        absolute, relative = field + "_at", field + "_s"
        for i, row in enumerate(rows):
            if absolute in row and relative in row:
                offset = (datetime.fromisoformat(row[absolute]) - origin).total_seconds()
                if offset != row[relative]:
                    raise ValidationError(f"{path}[{i}].{absolute}", "绝对时间与班次相对秒数不一致")
    for i, row in enumerate(snapshot["schedules"]):
        _interval(row, f"$.schedules[{i}]")
    if template := snapshot.get("conformance", {}).get("schedule"):
        _interval(template, "$.conformance.schedule")


def validate(name, payload, *, strict_unknown_fields=None):
    """Raise ValidationError at the first invalid JSON path; return the checked object."""
    return validate_wire("1.0", name, payload, strict_unknown_fields=strict_unknown_fields)


def _validate(name, payload, strict_unknown_fields):
    if name not in _definitions():
        raise ValidationError("$", "未声明的报文类型")
    _check(payload, _definitions()[name], "$")
    if (strict_unknown_fields if strict_unknown_fields is not None else _STRICT.get()):
        extra = next(unknown_fields(payload, _definitions()[name], "$", _definitions(), _accepts, field_path), None)
        if extra:
            raise ValidationError(extra, "严格模式发现未声明的扩展字段")
    _finite(payload, "$")
    if name == "snapshot":
        _calendar(payload)
    elif name == "commit" and payload["target"] == "schedule":
        for i, row in enumerate(payload["payload"]["allocations"]):
            _interval(row, f"$.payload.allocations[{i}]")
    return payload


def negotiate(client_version, server_version, planning_model, *, requires_v1_1=False):
    """Select a common wire version before requesting data. Never project a richer cut onto v1."""
    if any(v not in ("1.0", "1.1") for v in (client_version, server_version)):
        raise ValidationError("$.protocol_version", "未知的协议版本")
    if planning_model not in ("flow_sequence", "discrete_job_shop", "hybrid_plant"):
        raise ValidationError("$.planning_model", "未知的规划模型")
    version = min(client_version, server_version)
    if version == "1.0" and (planning_model == "hybrid_plant" or requires_v1_1):
        raise ValidationError("$.planning_model", "UNSUPPORTED_CAPABILITY: 此切面需要 v1.1")
    return version


def ready_for(health, plant_namespace, targets):
    """Preflight capabilities only. A positive result confers neither evidence nor approval."""
    validate_wire(health.get("protocol_version"), "health", health)
    if health["plant_namespace"] != plant_namespace or health["protocol_version"] != "1.1":
        return False
    rows = {row["target"]: row for row in health["target_capabilities"]}
    flags = ("read", "write", "readback", "compensate", "ready")
    required = tuple(targets)
    return bool(required) and all(t in rows and all(rows[t][k] for k in flags) for t in required)


def validate_wire(version, name, payload, *, strict_unknown_fields=True):
    """Use the negotiated route, never an untrusted body, to select the schema."""
    if version not in ("1.0", "1.1"):
        raise ValidationError("$.protocol_version", "不支持的协议版本")
    token = _VERSION.set(version)
    try:
        if version == "1.0":
            _reject_lossy_v1(name, payload)
        result = _validate(name, payload, strict_unknown_fields)
        if version == "1.1":
            from .contract_v1_1 import check_contract
            check_contract(name, payload)
        return result
    finally:
        _VERSION.reset(token)


def _reject_lossy_v1(name, payload):
    if not isinstance(payload, dict):
        return
    if name in ("snapshot", "health", "register"):
        for field in ("topology", "planning_models", "target_capabilities", "inventory_reservations",
                      "assembly_bindings"):
            if field in payload:
                raise ValidationError("$." + field, "UNSUPPORTED_CAPABILITY: 此字段需要 v1.1")
    if name in ("station_event", "allocation", "execution", "position"):
        for key in ("slot_id", "batch_id", "segment_id"):
            if key in payload:
                raise ValidationError("$." + key, "UNSUPPORTED_CAPABILITY: 此字段需要 v1.1")
    if name == "commit" and isinstance(payload.get("payload"), dict):
        for key in ("allocations", "executions"):
            rows = payload["payload"].get(key)
            for row in rows if isinstance(rows, list) else ():
                _reject_lossy_v1("allocation", row)
    if name == "snapshot":
        for field in ("schedules", "executions", "units", "buffer_events"):
            rows = payload.get(field)
            for i, row in enumerate(rows if isinstance(rows, list) else ()):
                if field == "units" and isinstance(row, dict):
                    row = row.get("current_position")
                if isinstance(row, dict) and row.keys() & {"slot_id", "batch_id", "segment_id"}:
                    raise ValidationError(f"$.{field}[{i}]", "UNSUPPORTED_CAPABILITY: 此记录需要 v1.1")
