"""Unit-route visit identities shared across flow scheduling projections."""

from .instances import default_instance_id


class ReentrantRoute(ValueError):
    """This physical route requires a scheduler supporting re-entry."""


def route_index(unit, stage, identifier=None):
    """Locate a physical visit. Repeated stages require a visit-specific identity."""
    route = unit["route"]
    choices = [i for i, name in enumerate(route) if name == stage]
    if len(choices) <= 1:
        return choices[0] if choices else None
    rows = unit.get("operation_instances", ())
    if rows and identifier:
        for i in choices:
            ident = rows[i].get("operation_instance_id") or default_instance_id(stage, unit["id"], rows[i].get("visit_index", 1))
            if ident == identifier:
                return i
    raise ReentrantRoute(f"Repeated stage requires a distinct visit identity: {unit['id']}/{stage}")


def route_instance(unit, stage, identifier=None, *, index=None):
    uid = unit["id"]
    at = route_index(unit, stage, identifier) if index is None else index
    rows = unit.get("operation_instances", ())
    row = rows[at] if at is not None and rows else {}
    visit = row.get("visit_index", 1)
    generated = default_instance_id(stage, uid, visit)
    if not isinstance(row.get("operation_instance_id", ""), str) or not isinstance(row.get("route_version", ""), str):
        raise ValueError(f"Invalid visit identity: {uid}/{stage}")
    if row.get("unit_id", uid) != uid:
        raise ValueError(f"Operation instance belongs to another unit: {uid}/{stage}")
    return dict(operation_id=stage, operation_instance_id=row.get("operation_instance_id") or generated,
                visit_index=visit, route_version=row.get("route_version", ""), unit_id=uid)


def flow_key(unit, stage, identifier=None, *, index=None):
    return unit["order"], route_instance(unit, stage, identifier, index=index)["operation_instance_id"]


def flow_task_index(units):
    result = {}
    for unit in units:
        bindings = unit.get("operation_instances", ())
        if len(set(unit["route"])) != len(unit["route"]) and not bindings:
            raise ReentrantRoute(f"Repeated stage requires distinct visit identities: {unit['id']}")
        if bindings and [r["operation_id"] for r in bindings] != list(unit["route"]):
            raise ValueError(f"Operation instances must correspond to the route: {unit['id']}")
        seen = set()
        for i, stage in enumerate(unit["route"]):
            identity = route_instance(unit, stage, index=i)
            visit = stage, identity["visit_index"]
            if visit in seen:
                raise ValueError(f"Duplicate physical stage visit: {unit['id']}/{visit}")
            seen.add(visit)
            key = unit["order"], identity["operation_instance_id"]
            if key in result:
                raise ValueError(f"Duplicate operation instance within order: {key}")
            result[key] = stage, unit["id"]
    return result
