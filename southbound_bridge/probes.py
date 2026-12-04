"""Restrict automatic validation writes to the nominated local fixture."""

import re

from .template import make_template


# Only the virtual validation project with this inert (unmapped) source is eligible.
IDLE_PROGRAM = "PROGRAM IdleCell\nVAR\n    Idle : BOOL;\nEND_VAR\nIdle := TRUE;\nEND_PROGRAM\n"


def local_control(config):
    plc = config.get("openplc", {})
    return (plc.get("base_url") == "https://127.0.0.1:38443" and plc.get("modbus_host") == "127.0.0.1"
            and plc.get("modbus_port") == 31502 and config.get("fuxa", {}).get("base_url") == "http://127.0.0.1:38881")


def templates(service, view):
    order = service.test_order_id
    if not order or service.environment_mode != "validation":
        return {}
    row = make_template(view, order)
    active = [r for r in view["schedules"] if r["order_id"] == order]
    anchor = row or (active[0] if len(active) == 1 else None)
    result = {"schedule": row} if row else {}
    if anchor:
        execution = _dispatch(view, anchor)
        if execution:
            result["execution"] = execution
    if view["control"] and local_control(service.config.raw_config):
        result["control"] = dict(resource_ids=sorted(r["resource_id"] for r in view["control"]),
                                 structured_text="(* IUOS validation *)\n" + IDLE_PROGRAM)
    return result


def _dispatch(view, row):
    order, op = row["order_id"], row["operation_id"]
    old = next((r for r in view["executions"] if r["order_id"] == order and r["operation_id"] == op
                and r["state"] == "scheduled" and r.get("unit_id") == row.get("unit_id")
                and r.get("operation_instance_id") == row.get("operation_instance_id")
                and r.get("visit_index", 1) == row.get("visit_index", 1) and r.get("route_version", "") == row.get("route_version", "")), None)
    if old is None and view["plant"]["planning_model"] != "flow_sequence":
        return None
    uid = row.get("unit_id", order + "/1")
    prior = old or dict(execution_id=f"validation/{order}/{op}/{uid}", order_id=order, unit_id=uid,
                        operation_id=op, state="scheduled", completed_quantity=0,
                        **{k: row[k] for k in ("operation_instance_id", "visit_index", "route_version") if k in row},
                        process_version=view["revisions"]["planning:spec"])
    return {**prior, "resource_id": row["resource_ids"][0], "starts_at": row["starts_at"], "ends_at": row["ends_at"]}


def check_template(service, view, body):
    target, payload = body["target"], body["payload"]
    expected = view.get("conformance", {}).get(target)
    if not expected:
        raise PermissionError("当前隔离测试订单没有此类可逆写入模板")
    if target == "control":
        if payload != expected:
            raise PermissionError("仅允许未映射的隔离验证程序")
        port = service.source.adapters.control
        token = view["revisions"]["control:" + expected["resource_ids"][0]]
        port.validate_partial_project(token, lambda source, _ids: source == IDLE_PROGRAM)
        return
    field = "allocations" if target == "schedule" else "executions"
    rows = payload.get(field, [])
    if len(rows) != 1 or set(payload) != {field}:
        raise PermissionError("隔离验收仅接受单行模板")
    row = dict(rows[0])
    if target == "schedule":
        if not re.fullmatch(r"T1-[a-fA-F0-9]{32}", row.get("allocation_id", "")):
            raise PermissionError("非法验收排程标识")
        row["allocation_id"] = expected["allocation_id"]
    if row != expected:
        raise PermissionError("请求与限定的验收模板不一致")
