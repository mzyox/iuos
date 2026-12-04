"""MCP JSON-RPC transport and the eight kernel tool bindings."""

from http import HTTPStatus
import json
from secrets import token_urlsafe
from threading import Lock

from iuos.domain import FidelityError, canonical_json
from iuos.engine import verify_plan
from iuos.engine.verifier import check_source_cut
from iuos.engine.solver import CoverageError, plan_schedule
from iuos.engine.saga import dispatch_targets, verification_resources

from .container import KernelRuntime
from .planning_view import diagnostics, snapshot_payload
from ._reports import REPORT_FILTER


_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "2026-07-28")
_INSTRUCTIONS = (
    "Use the read, plan, and verify tools to prepare a change. "
    "Explain unsupported constraints, material shortages and sufficient conflict sets. Distinguish UNKNOWN "
    "from proven infeasibility. Disclose temporary windows and tardiness. Dispatch and recovery stage "
    "pending tickets only. A human operator resolves them out of band through the Ring-0 cockpit. "
    "For reports use iuos_diagnose with reports={}. Never dispatch from a report, a pending prerequisite, "
    "or a simulation. Confirm each target by read-back. Never request operator credentials."
)
_STR = {"type": "string"}
_STRINGS = {"type": "array", "items": _STR}
_BOOL = {"type": "boolean"}
_ORDER_FILTERS = {
    "order_ids": _STRINGS,
    "work_order_ids": {**_STRINGS, "description": "Alias for order_ids."},
}


_WINDOW = {
    "type": "object", "additionalProperties": False,
    "properties": {key: _STR for key in ("resource_id", "starts_at", "ends_at", "reason")},
    "required": ["resource_id", "starts_at", "ends_at", "reason"],
}


def _tool(name, description, properties, *required):
    return {
        "name": name, "description": description,
        "inputSchema": {
            "type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False,
        },
    }


_TOOLS = (
    _tool("iuos_snapshot", "实时同步厂区状态，支持按 ERP、CAPP、APS、MES、SCADA、PLC 域或工单/资源筛选。",
          {**_ORDER_FILTERS, "domains": _STRINGS, "resource_ids": _STRINGS}),
    _tool("iuos_diagnose", "跨系统诊断。传 reports 仅读取会话报告，不启动求解或执行。",
          {**_ORDER_FILTERS, "reports": REPORT_FILTER}),
    _tool("iuos_audit_trace", "读取近期 Ring-0 不可篡改审计日志，并校验 SHA-256 哈希链完整性。",
          {"limit": {"type": "integer", "minimum": 0}}),
    _tool("iuos_plan_schedule", "自动选择完整覆盖约束的策略，按秒排程。无解时返回充分冲突集及缺料证据。",
          {**_ORDER_FILTERS, "horizon_min": {"type": "integer", "minimum": 1},
           "horizon_s": {"type": "integer", "minimum": 1, "description": "距班次起点的秒数，与 horizon_min 互斥。"},
           "freeze_horizon_s": {"type": "integer", "minimum": 0, "default": 0,
                                "description": "Freeze baseline starts within this many seconds of the planning time."},
           "baseline_plan_id": {**_STR, "description": "Retained baseline candidate. Defaults to current APS allocations."},
           "baseline_plan": {"type": "object", "properties": {"plan_id": _STR}, "required": ["plan_id"],
                             "additionalProperties": False, "description": "Reference to a retained baseline candidate."},
           "objective": {**_STR, "enum": ["makespan", "makespan_energy", "energy", "changeover", "reschedule_stable"]},
           **{k: {"type": "integer", "minimum": 0, "default": 1, "description": explanation} for k, explanation in (
               ("alpha", "Weight per resource reassignment."), ("beta", "Weight per position of sequence displacement."),
               ("gamma", "Weight per second of start-time change."))},
           "retention_tolerance_s": {"type": "integer", "minimum": 0, "default": 0},
           "use_warm_start": {**_BOOL, "default": True, "description": "Hint the solver with the retained schedule."},
           "use_lns": {**_BOOL, "default": False, "description": "Search bounded neighborhoods of an incumbent."},
           "lns_neighborhood_size": {"type": "integer", "minimum": 1, "default": 12},
           "random_seed": {"type": "integer", "minimum": 0, "maximum": 2147483647, "default": 42},
           "strategy": {**_STR, "description": "默认自动选择，可指定 flow_sequence 或 discrete_job_shop。"},
           "as_of": {**_STR, "description": "滚动重排时点，带 UTC 偏移且精确到整秒。"},
           "ad_hoc_unavailable_windows": {"type": "array", "items": _WINDOW,
                                          "description": "仅本次求解生效的临时停机窗，须注明理由。"},
           "allow_tardiness": {**_BOOL, "description": "显式允许拖期，优先最小化加权总拖期秒数。"},
           "diagnose_thresholds": {**_BOOL, "description": "固定其余输入，额外搜索可行性临界时刻。"}}),
    _tool("iuos_verify_plan", "使用 Z3 对候选排程做形式化校验，并可按需生成与证明 PLC 安全联锁代码。",
          {"plan_id": _STR, "include_plc_codegen": {**_BOOL, "description":
              "Return generated ST, standby_resources and st_proof_model. UNSAT assumes truthful BOOL inputs "
              "MachineReady, SafetyInterlockOk and EmergencyStopN within the supported ST subset."}}, "plan_id"),
    _tool("iuos_stage_dispatch", "核验实时版本与安全证书，暂存待操作员带外确认的派工审批单。",
          {"plan_id": _STR, "cert_id": _STR, "reason": _STR}, "plan_id", "cert_id"),
    _tool("iuos_approval_status", "查询审批单当前状态以及各工业系统的写后回读回执。",
          {"approval_id": _STR}, "approval_id"),
    _tool("iuos_stage_recovery", "为未完成的 Saga 事务暂存待操作员确认的逆向补偿与恢复审批单。",
          {"tx_id": _STR, "reason": _STR, "reconcile_control": {
              **_BOOL, "description": "提交恢复现场 PLC 项目至事务备份的审批，绑定当前程序哈希和运行状态。"},
           "reconcile_records": {**_BOOL, "description": "按事务回执逐条读取 APS/MES 记录，审批恢复所列字段或删除事务新建的行。"}}, "tx_id"),
)
_TOOL_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in _TOOLS}
_JSON_TYPES = {"string": str, "array": list, "integer": int, "boolean": bool, "object": dict}


def _valid_argument(value, schema):
    if type(value) is not _JSON_TYPES[schema["type"]]:
        return False
    if "properties" in schema:
        return set(schema["required"]) <= value.keys() and all(
            key in schema["properties"] and _valid_argument(item, schema["properties"][key])
            for key, item in value.items())
    if "items" in schema:
        return all(_valid_argument(item, schema["items"]) for item in value)
    if "minimum" in schema and value < schema["minimum"]:
        return False
    if "maximum" in schema and value > schema["maximum"]:
        return False
    return "enum" not in schema or value in schema["enum"]


def _tool_arguments(name, arguments):
    if not isinstance(name, str) or name not in _TOOL_SCHEMAS:
        raise ValueError("Unknown MCP tool")
    if not isinstance(arguments, dict):
        raise ValueError("Tool arguments must be an object")
    schema = _TOOL_SCHEMAS[name]
    if set(schema["required"]) - arguments.keys():
        raise ValueError("Missing required tool arguments")
    for key, value in arguments.items():
        if key not in schema["properties"] or not _valid_argument(value, schema["properties"][key]):
            raise ValueError(f"Invalid tool argument: {key}")
    args = dict(arguments)
    if "work_order_ids" in args:
        alias = args.pop("work_order_ids")
        if args.setdefault("order_ids", alias) != alias:
            raise ValueError("order_ids and work_order_ids disagree")
    return args


def _error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _remove_credential(value, secret):
    if isinstance(value, str):
        return value.replace(secret, "")
    if isinstance(value, dict):
        return {key.replace(secret, ""): _remove_credential(item, secret) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_remove_credential(item, secret) for item in value]
    return value


class McpRouter:
    def __init__(self, runtime: KernelRuntime):
        self.runtime = runtime
        self._sessions = set()
        self._session_lock = Lock()
        self._tools = dict(zip(_TOOL_SCHEMAS, (
            self._snapshot, self._diagnose, self._audit_trace, self._plan_schedule, self._verify_plan,
            self._stage_dispatch, runtime.coordinator.get_ticket, self._stage_recovery,
        ), strict=True))

    def end_session(self, session_id):
        with self._session_lock:
            self._sessions.discard(session_id)

    def handle_jsonrpc(self, body, headers):
        """Return an HTTP status, optional JSON-RPC response, and optional session ID."""
        request_headers = {name.lower(): value for name, value in headers.items()}
        session_id = request_headers.get("mcp-session-id")
        version = request_headers.get("mcp-protocol-version")
        if session_id is not None:
            with self._session_lock:
                if session_id not in self._sessions:
                    return HTTPStatus.NOT_FOUND, _error(None, -32600, "Unknown session"), None
        if version is not None and version not in _VERSIONS:
            return HTTPStatus.BAD_REQUEST, _error(None, -32600, "Unsupported protocol version"), session_id
        response = self._dispatch(body)
        if response is None:
            return HTTPStatus.ACCEPTED, None, session_id
        if "result" in response and body["method"] == "initialize":
            with self._session_lock:
                if session_id is None:
                    session_id = token_urlsafe(24)
                    self._sessions.add(session_id)
        return HTTPStatus.OK, _remove_credential(response, self.runtime.approval_secret), session_id

    def _dispatch(self, body):
        if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or not isinstance(body.get("method"), str):
            return _error(None, -32600, "Invalid Request")
        if "id" not in body:
            return None
        request_id, method = body["id"], body["method"]
        if request_id is not None and type(request_id) not in (str, int):
            return _error(None, -32600, "Invalid request ID")
        params = body.get("params", {})
        if not isinstance(params, dict):
            return _error(request_id, -32602, "Parameters must be an object")
        try:
            result = self._request(method, params)
        except ValueError as exc:
            return _error(request_id, -32602, str(exc))
        except KeyError:
            return _error(request_id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _request(self, method, params):
        match method:
            case "initialize":
                requested = params.get("protocolVersion", _VERSIONS[-1])
                if not isinstance(requested, str):
                    raise ValueError("protocolVersion must be a string")
                return {
                    "protocolVersion": requested if requested in _VERSIONS else _VERSIONS[-1],
                    "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                    "serverInfo": {"name": "iuos-kernel", "version": "0.1.0"},
                    "instructions": _INSTRUCTIONS,
                }
            case "ping" | "notifications/initialized":
                return {}
            case "resources/list":
                return {"resources": []}
            case "prompts/list":
                return {"prompts": []}
            case "tools/list":
                return {"tools": _TOOLS}
            case "tools/call":
                return self._call_tool(params.get("name"), params.get("arguments", {}))
            case _:
                raise KeyError(method)

    def _call_tool(self, name, arguments):
        args = _remove_credential(_tool_arguments(name, arguments), self.runtime.approval_secret)
        try:
            with self.runtime.operation_lock:
                result = self._tools[name](**args)
            structured = _remove_credential(json.loads(canonical_json(result)), self.runtime.approval_secret)
            if name == "iuos_verify_plan":
                structured["ok"] = structured["verified"]
            if name == "iuos_plan_schedule":
                structured.pop("flow_result", None)  # Internal replay evidence stays with the candidate.
                structured.pop("baseline_operations", None)
            return {"content": [{"type": "text", "text": canonical_json(structured)}],
                    "structuredContent": structured, "isError": False}
        except CoverageError as exc:
            return {"content": [{"type": "text", "text": str(exc)}], "isError": True,
                    "structuredContent": {"strategy_id": exc.strategy_id, "unsupported": exc.unsupported}}
        except FidelityError as exc:
            details = {key: getattr(exc, key) for key in ("source_constraints_digest", "normalized_constraints_digest",
                                                           "missing_constraints")}
            details = _remove_credential(json.loads(canonical_json(details)), self.runtime.approval_secret)
            return {"content": [{"type": "text", "text": str(exc)}], "isError": True, "structuredContent": details}
        except KeyError:
            message = "The requested kernel record was not found"
        except ValueError as exc:
            message = str(exc)
        except Exception:
            message = "The kernel could not complete the tool call"
        return {"content": [{"type": "text", "text": message}], "isError": True}

    def _snapshot(self, order_ids=None, resource_ids=None, domains=None):
        graph = self.runtime.sync_snapshot(order_ids, resource_ids)
        return snapshot_payload(graph, self.runtime.latest_plan, domains, order_ids, resource_ids,
                                verified_plan_id=self.runtime.verified_plan_id)

    def _diagnose(self, order_ids=None, reports=None):
        if reports is not None:
            return {"reports": self.runtime.reports.page(self.runtime, reports, order_ids)}
        graph = self.runtime.sync_snapshot(order_ids)
        return diagnostics(graph, self.runtime.config.max_spindle_temp_c, order_ids)

    def _audit_trace(self, limit=None):
        return {"entries": self.runtime.ring0.list_audit(limit), "chain_valid": self.runtime.ring0.verify_audit_chain()}

    def _plan_schedule(self, order_ids=None, baseline_plan_id=None, baseline_plan=None, **options):
        if baseline_plan is not None:
            if baseline_plan_id is not None and baseline_plan_id != baseline_plan["plan_id"]:
                raise ValueError("baseline_plan and baseline_plan_id disagree")
            baseline_plan_id = baseline_plan["plan_id"]
        if baseline_plan_id is not None:
            if baseline_plan_id not in self.runtime.plans:
                self.runtime.reports.failure(self.runtime.config.plant_namespace, order_ids, "BASELINE_UNAVAILABLE",
                                             baseline_plan_id=baseline_plan_id)
            options["baseline_plan"] = self.runtime.plans[baseline_plan_id]
        graph = None
        try:
            graph, wire = self.runtime.planning_cut(order_ids)
            plan = plan_schedule(graph, order_ids, shift_start=self.runtime.config.shift_start,
                                 plant_timezone=self.runtime.config.timezone, **options)
        except CoverageError as exc:
            self.runtime.reports.failure(self.runtime.config.plant_namespace, order_ids, "UNSUPPORTED", graph=graph,
                                         unsupported=exc.unsupported, strategy_id=exc.strategy_id)
            raise
        except FidelityError:
            self.runtime.reports.failure(self.runtime.config.plant_namespace, order_ids, "FIDELITY_ERROR", graph=graph)
            raise
        self.runtime.reports.plan(graph, plan, wire)
        if plan.feasible:
            self.runtime.coordinator.register_plan(plan)
            self.runtime.plans[plan.plan_id] = plan
            if graph.snapshot_id is not None:
                self.runtime.plan_snapshots[plan.plan_id] = graph
                if wire is not None:
                    self.runtime.plan_wire_cuts[graph.snapshot_id] = wire
        self.runtime.latest_plan = plan if plan.feasible else None
        return plan

    def _verify_plan(self, plan_id, include_plc_codegen=False):
        if include_plc_codegen and self.runtime.adapters.control is None:
            raise ValueError("当前厂区配置未启用 PLC 控制程序生成。")
        if include_plc_codegen and (check := getattr(self.runtime.adapters.control, "require_dispatchable", None)):
            check()
        plan = self.runtime.plans[plan_id]
        live = None
        if plan.consistency is not None:
            graph = self.runtime.plan_snapshots[plan_id]
            live = self.runtime.sync_snapshot()
            check_source_cut(plan, live, live=True)
        else:
            graph = (self.runtime.sync_snapshot() if include_plc_codegen or not plan.operations
                     else self.runtime.sync_snapshot(dispatch_targets(plan)[0], verification_resources(plan)))
        baseline = self.runtime.plans[plan.baseline_plan_id] if plan.baseline_plan_id is not None else None
        machine = self.runtime.coordinator.machine_profile
        cert = verify_plan(plan, graph, baseline_plan=baseline, max_spindle_temp_c=self.runtime.config.max_spindle_temp_c,
                           include_plc_codegen=include_plc_codegen, machine_profile=machine)
        if cert.verified and live is not None:
            checked = verify_plan(plan, live, baseline_plan=baseline, max_spindle_temp_c=self.runtime.config.max_spindle_temp_c,
                                  include_plc_codegen=include_plc_codegen, live_recheck=True, machine_profile=machine)
            if not checked.verified:
                cert = checked
            elif checked.cert_id != cert.cert_id:
                raise ValueError("Fresh southbound inputs differ from the original certificate")
        self.runtime.verified_plan_id = plan.plan_id if cert.verified else ""
        if cert.verified:
            self.runtime.coordinator.register_cert(cert)
        self.runtime.reports.certificate(cert)
        return cert

    def _stage_dispatch(self, plan_id, cert_id, reason=""):
        self.runtime.prime_cockpit()
        ticket = self.runtime.coordinator.stage_dispatch(plan_id, cert_id, reason)
        self.runtime.events.publish("approval.staged", ticket)
        return ticket

    def _stage_recovery(self, tx_id, reason="", reconcile_control=False, reconcile_records=False):
        self.runtime.prime_cockpit()
        ticket = self.runtime.coordinator.stage_recovery(tx_id, reason, reconcile_control=reconcile_control,
                                                         reconcile_records=reconcile_records)
        self.runtime.events.publish("approval.staged", ticket)
        return ticket
