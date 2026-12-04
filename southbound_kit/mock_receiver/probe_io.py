"""Bounded validation traffic and semantic, cache-bypassing read-back."""

from .evidence import require
from .validation import validate
from .wire import PLANE_B, encode, expect, request


def read_snapshot(adapter, *, checked=False):
    view = expect(adapter + PLANE_B + "snapshot?bypass_cache=true", probe=True)
    validate("snapshot", view)
    if checked:
        require(view.get("consistency") == "revision_checked", "SNAPSHOT_DRIFT 快照未经版本核验")
    return view


def revision_match(adapter, snapshot):
    live = expect(adapter + PLANE_B + "revisions", {"bypass_cache": True}, probe=True)
    validate("revisions_response", live)
    require(live["revisions"] == snapshot["revisions"], "$.revisions 强一致快照与实时版本不符")
    return live["revisions"]


def validation_health(adapter):
    health = expect(adapter + PLANE_B + "health", probe=True)
    validate("health", health)
    require(health.get("environment_mode") == "validation",
            "PRODUCTION_WRITE_FORBIDDEN 仅可在显式隔离验证环境运行探测")
    return health


def probe_request(adapter, route, body, *, retry=False, lose_first_response=False):
    validation_health(adapter)
    url = adapter + PLANE_B + route
    try:
        result = request(url, body, probe=True)
        if lose_first_response and result[0] == 200:
            # At this client boundary the server has committed; the caller has no receipt.
            raise TimeoutError("验证客户端丢弃首次成功应答")
    except (OSError, ValueError):
        if not retry:
            raise
    else:
        if result[0] < 500 or not retry:
            return result
    validation_health(adapter)
    return request(url, body, probe=True)


def _active(rows):
    return sorted((row for row in rows if row.get("docstatus") != 2
                   and row.get("state") not in ("cancelled", "canceled")), key=encode)


def durable_state(snapshot):
    controls = [{k: v for k, v in row.items() if k != "observed_at"} for row in snapshot["control"]]
    fixed = {name: sorted(snapshot[name], key=encode) for name in ("orders", "buffers", "assemblies")}
    fixed["units"] = sorted(({k: v for k, v in row.items() if k != "position_revision"} for row in snapshot["units"]),
                            key=encode)
    for key in ("schedules", "executions"):
        fixed[key] = _active(snapshot[key])
    materials = {k: sorted(snapshot["materials"][k], key=encode) for k in ("requirements", "supplies")}
    return {**fixed, "plant": snapshot["plant"], "processes": snapshot["processes"], "materials": materials,
            "layout": {row["resource_id"]: row["layout"] for row in snapshot["resources"]},
            "control": sorted(controls, key=encode),
            "pending_transactions": sorted(snapshot["pending_transactions"], key=encode)
            if isinstance(snapshot.get("pending_transactions"), list) else None}


def positions(view):
    return {row["unit_id"]: (row["position_revision"], row["current_position"]) for row in view["units"]}


def check_positions(initial, view):
    for key, (revision, position) in positions(view).items():
        if key in initial:
            old, prior_position = initial[key]
            require(revision >= old and (position == prior_position or revision > old),
                    f"$.units {key} 位置与单调版本不一致")


def assert_baseline(adapter, expected, initial_positions=None):
    view = read_snapshot(adapter, checked=True)
    revision_match(adapter, view)
    if initial_positions is not None:
        check_positions(initial_positions, view)
    final = durable_state(view)
    changed = [key for key in expected if expected[key] != final[key]]
    require(not changed, "补偿后有效业务状态存在差异 " + "、".join(changed))
    return final
