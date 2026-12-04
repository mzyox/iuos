"""Authoritative routing evidence for released repair work and repeated physical visits."""

REPAIR_STATES = ("repair", "rework")


def declared_route(unit, catalog=()):
    route = unit.get("route", ())
    return bool(unit.get("operation_instances") or len(set(route)) < len(route) or set(route).intersection(catalog))


def routed_units(units, flow, catalog=None):
    catalog = catalog or {}
    for unit in units:
        if unit.get("unit_kind") == "subassembly" or unit.get("status") in REPAIR_STATES:
            return True
        names = [r["operation_id"] for r in unit.get("operation_instances", ())] or [
            catalog.get(ref, ref) for ref in unit.get("route", ())]
        if flow and len(set(names)) < len(names):
            return True
    return False


def rework_coverage(graph, resolve_routes):
    finished = {(r.order_id, r.operation_instance_id) for r in graph.executions.values() if r.state == "completed"}
    routes = None
    for unit in graph.units:
        uid, order = unit["unit_id"], unit["order_id"]
        route = unit["route"]
        bindings = unit.get("operation_instances", ())
        names = [r["operation_id"] for r in bindings] or route
        repeats = len(set(names)) < len(names)
        if unit.get("status") not in REPAIR_STATES:
            if graph.planning.flow and repeats and not bindings:
                yield "flow_reentry", uid
            if unit.get("status", "normal") not in ("normal", "hold", "scrapped"):
                yield "unit_rework_repair", uid
            continue
        try:
            if routes is None:
                routes = resolve_routes(graph)
            visits = routes[uid]
            ids = {(order, v.operation_instance_id) for v in visits}
            seen = {(v.operation_id, v.visit_index) for v in visits}
            catalog = [v.operation_instance_id for v in visits if v.operation_instance_id != v.operation_id]
            valid = (declared_route(unit, catalog) and len(visits) == len(ids) == len(seen) and bool(ids - finished))
        except (ValueError, KeyError, TypeError, IndexError):
            valid = False
        if not valid:
            yield "unit_rework_repair", uid
            yield "missing_rework_route", uid
