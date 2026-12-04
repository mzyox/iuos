"""Desktop catalog and chat routes on the kernel HTTP server."""

from http import HTTPStatus
import re
from urllib.parse import unquote, urlsplit

from .mcp_server import _TOOLS


_CONFIG = "/api/v1/agent/config"
_SESSIONS = "/api/v1/agent/sessions"
_SESSION = re.compile(r"/api/v1/agent/sessions/([^/]+)")
_MESSAGES = re.compile(r"/api/v1/agent/sessions/([^/]+)/messages")
_CANCEL = re.compile(r"/api/v1/agent/sessions/([^/]+)/cancel")
_ADAPTERS = (
    ("order", "ERP", "生产订单", "ERPNext v16", "HTTP", "erpnext"),
    ("process", "CAPP", "工艺路线", "ERPNext v16", "HTTP", "erpnext"),
    ("schedule", "APS", "高级排程", "frePPLe 9.19", "HTTP", "frepple"),
    ("execution", "MES", "生产执行", "ERPNext v16", "HTTP", "erpnext"),
    ("telemetry", "SCADA", "设备遥测", "FUXA", "HTTP", "fuxa"),
    ("control", "PLC", "设备控制", "OpenPLC v4", "HTTPS / Modbus TCP", "openplc"),
)


_TOOL_TITLES = {
    "iuos_snapshot": "实时厂区快照",
    "iuos_diagnose": "跨系统异常诊断",
    "iuos_audit_trace": "Ring-0 审计溯源",
    "iuos_plan_schedule": "CP-SAT 智能排程",
    "iuos_verify_plan": "排程与安全形式化校验",
    "iuos_stage_dispatch": "暂存派工审批单",
    "iuos_approval_status": "审批与回执查询",
    "iuos_stage_recovery": "暂存 Saga 故障恢复",
}


def _skill_catalog(root):
    for path in sorted(root.glob("dsh/skills/*/SKILL.md")):
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError):
            continue
        if not lines or lines[0] != "---" or "---" not in lines[1:]:
            continue
        end = lines.index("---", 1)
        details = {}
        for line in lines[1:end]:
            key, _, value = line.partition(":")
            if key in ("name", "description"):
                details[key] = value.strip().strip("\"'")
        heading = next((line[2:].strip() for line in lines[end + 1:] if line.startswith("# ")), "")
        if details.get("name"):
            yield {"name": details["name"], "title": heading or details["name"],
                   "description": details.get("description", ""), "path": path.relative_to(root).as_posix()}


def _authority(host, port):
    if not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9_.:\-]+", host):
        return ""
    address = f"[{host}]" if ":" in host else host
    return f"{address}:{port}" if type(port) is int and 0 < port < 65536 else address


def _endpoint(config, section):
    # Display the network address only. Paths and query strings can contain credentials.
    base_url = config.get("base_url")
    endpoints = []
    if isinstance(base_url, str):
        try:
            url = urlsplit(base_url)
            authority = _authority(url.hostname, url.port)
            if url.scheme in ("http", "https") and authority:
                endpoints.append(f"{url.scheme}://{authority}")
        except ValueError:
            pass
    if section == "openplc":
        host, port = config.get("modbus_host"), config.get("modbus_port")
        if type(port) is int and 0 < port < 65536 and (authority := _authority(host, port)):
            endpoints.append(f"modbus://{authority}")
    return " · ".join(endpoints)


def catalog_payload(runtime) -> dict:
    root = runtime.dsh_bridge.workspace_root
    config = runtime.config.raw_config
    return {
        "workspace_root": str(root),
        "plant_namespace": runtime.config.plant_namespace,
        "tools": [{**tool, "title": _TOOL_TITLES[tool["name"]]} for tool in _TOOLS],
        "skills": list(_skill_catalog(root)),
        "adapters": [
            {"key": key, "code": code, "name": name, "software": software, "protocol": protocol,
             "endpoint": _endpoint(config.get(section, {}), section)}
            for key, code, name, software, protocol, section in _ADAPTERS
            if getattr(runtime.adapters, key, None) is not None
        ],
    }


def dispatch_agent(handler):
    runtime = handler.server.runtime
    bridge = runtime.dsh_bridge
    route = handler.route
    if handler.command == "GET":
        readers = {"/api/v1/catalog": lambda: catalog_payload(runtime),
                   _CONFIG: bridge.public_config, _SESSIONS: bridge.list_sessions}
        if route not in readers:
            return False
        handler._json(HTTPStatus.OK, readers[route]())
        return True

    messages = _MESSAGES.fullmatch(route) if handler.command == "POST" else None
    cancellation = _CANCEL.fullmatch(route) if handler.command == "POST" else None
    deletion = _SESSION.fullmatch(route) if handler.command == "DELETE" else None
    if not (messages or cancellation or deletion or (handler.command == "POST" and route in (_CONFIG, _SESSIONS))):
        return False
    if not handler._require_operator_token():
        return True
    try:
        if deletion:
            bridge.delete_session(unquote(deletion[1]))
            handler._send(HTTPStatus.NO_CONTENT)
        elif cancellation:
            handler.close_connection = True
            handler._json(HTTPStatus.OK, bridge.cancel_session(unquote(cancellation[1])))
        else:
            _write_agent(handler, runtime, bridge, route, messages)
    except KeyError:
        handler._error(HTTPStatus.NOT_FOUND, "会话不存在。")
    except (ValueError, RecursionError) as exc:
        handler._error(HTTPStatus.BAD_REQUEST, str(exc))
    except RuntimeError as exc:
        handler._error(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
    except OSError:
        handler._error(HTTPStatus.SERVICE_UNAVAILABLE, "无法保存模型设置或会话。")
    return True


def _write_agent(handler, runtime, bridge, route, messages):
    body = handler._read_json()
    if not isinstance(body, dict):
        raise ValueError("请求体必须是 JSON 对象。")
    if any(isinstance(value, str) and runtime.approval_secret in value for value in body.values()):
        raise ValueError("请勿在请求正文中填写操作员令牌。")
    if route == _CONFIG:
        handler._json(HTTPStatus.OK, bridge.update_config(body))
    elif route == _SESSIONS:
        handler._json(HTTPStatus.CREATED, bridge.create_session(body.get("title", "")))
    else:
        handler._json(HTTPStatus.ACCEPTED, bridge.send_message(unquote(messages[1]), body.get("text")))
