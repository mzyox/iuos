"""Bind schedule hints and MES facts to physical unit/operation routes."""

from collections import defaultdict
from dataclasses import dataclass, field
from itertools import product

from southbound_kit.mock_receiver.wire import operation_instance_id

from .calendar import second
from .wait_limits import bind_buffer_transfers


@dataclass
class Task:
    unit: dict
    spec: dict
    choices: tuple
    endpoints: frozenset
    predecessors: set = field(default_factory=set)
    successors: set = field(default_factory=set)
    unobserved_wait_predecessors: set = field(default_factory=set)
    release: int = 0
    sequence: int = 0
    actual: dict | None = None
    resources: tuple = ()
    start: int | None = None
    end: int | None = None
    released: int | None = None

    @property
    def key(self):
        uid, token = self.location
        instance = self.spec.get("_instance_id") or operation_instance_id(token, uid)
        return self.unit["order_id"], instance

    @property
    def location(self):
        return self.unit["unit_id"], self.spec["operation_id"]

    def duration(self):
        cycles = self.spec.get("parameters", {}).get("resource_cycle_s", {})
        return max((cycles[r] for r in self.resources if r in cycles), default=self.spec["duration_s"])

    def record(self):
        uid, op = self.location
        return dict(unit_id=uid, order_id=self.unit["order_id"], operation_id=op,
                    resource_ids=list(self.resources), start_s=self.start, end_s=self.end,
                    release_s=self.released, locked=self.actual is not None)


def _choices(spec, resources, flow):
    roles = list(dict.fromkeys(spec.get("required_roles", []))) or [None]
    capabilities = set(spec.get("required_capabilities", []))
    if flow:
        stage = spec.get("_definition", spec["operation_id"])
        resources = {rid: row for rid, row in resources.items() if row.get("role") == stage}
        if len(roles) > 1:
            return ()
    groups = [[rid for rid, row in resources.items() if (role is None or role in (rid, row.get("role"), *row.get("groups", [])))
               and capabilities.issubset(row.get("capabilities", []))] for role in roles]
    return tuple(dict.fromkeys(combo for combo in product(*groups) if len(set(combo)) == len(roles)))


def delegated_visits(snapshot, units):
    # In a BOM route, parent predecessor names can refer to operations physically run on bound children.
    aliases = defaultdict(set)
    definitions = snapshot.get("_definitions", {})
    specs = {op["operation_id"]: op for op in snapshot["processes"]["operations"]}
    for binding in snapshot.get("assemblies", []):
        parent, marriage = binding["parent_unit_id"], binding["operation_id"]
        parent_route = units[parent]["route"]
        prior = parent_route[:parent_route.index(marriage)]
        preds = specs[marriage]["predecessor_ids"]
        for slot in binding["slots"]:
            for child in slot["bound_unit_ids"]:
                for op in units.get(child, {}).get("route", []):
                    stage = definitions.get(op, op)
                    if stage == definitions.get(marriage, marriage):
                        continue
                    if stage not in parent_route:
                        aliases[parent, stage].add((child, op))
                    if units[parent].get("operation_instances"):
                        continue
                    for token in prior:
                        ident = snapshot.get("_instances", {}).get(token, operation_instance_id(stage, parent))
                        if (definitions.get(token, token) == stage and ident == operation_instance_id(stage, parent)
                                and token in preds and token not in units[parent].get("_declared_tokens", ())):
                            aliases[parent, token].add((child, op))
    return aliases


def _ancestry(route, ops):
    result, frontier = set(), list(route)
    while frontier:
        op = frontier.pop()
        if op not in result:
            result.add(op)
            frontier.extend(ops[op].get("predecessor_ids", []))
    return result


def _attach_edges(tasks, locations, units, aliases, ops, is_flow, joins):
    for key, task in tasks.items():
        uid, op = task.location
        preds = list(task.spec.get("predecessor_ids", []))
        route = units[uid]["route"]
        if op in route and (i := route.index(op)) and (is_flow or not preds and (
                task.unit.get("unit_kind") == "subassembly" or (uid, route[i - 1]) in joins)):
            preds.append(route[i - 1])
        frontier = []
        for pred in preds:
            children = joins.get((uid, op), {}).get(pred)
            if children and pred in route and route.index(pred) > route.index(op):
                frontier.extend(children)
            else:
                frontier.append((uid, pred))
        bounded = "max_wait_s" in task.spec.get("parameters", {})
        visited = set()
        while frontier:
            node = frontier.pop()
            if node in visited:
                continue
            visited.add(node)
            for other in aliases.get(node, {node}):
                target = locations.get(other)
                if target is None:
                    if bounded and node[0] == uid and node[1] in preds:
                        task.unobserved_wait_predecessors.add(other[1])
                    frontier.extend((other[0], p) for p in ops[other[1]].get("predecessor_ids", []))
                    continue
                task.predecessors.add(target)
                tasks[target].successors.add(key)


def _record_targets(row, units, allowed, aliases, used, actual):
    op = row["operation_id"]
    uid = row.get("unit_id")
    if uid and op.endswith("/" + uid) and op not in allowed.get(uid, ()):
        op = op.removesuffix("/" + uid)
    if uid:
        if uid not in units or units[uid]["order_id"] != row["order_id"]:
            raise ValueError("Operation record references an unknown or mismatched unit")
        keys = sorted(aliases.get((uid, op), {(uid, op)}))
    else:
        primaries = [(u["unit_id"], op) for u in units.values() if u["order_id"] == row["order_id"]
                     and u.get("unit_kind", "primary") == "primary" and op in allowed[u["unit_id"]]]
        past = actual and row["state"] == "completed"
        primaries.sort(key=lambda p: (op in units[p[0]]["route"]) == past)
        keys = [key for p in primaries for key in sorted(aliases.get(p, {p})) if key not in used]
        count = row.get("quantity") or (row.get("completed_quantity") if actual else None) or len(keys)
        keys = keys[:count]
    if not keys or any(step not in allowed.get(token, ()) for token, step in keys):
        raise ValueError("Operation record references work outside the frozen routing")
    if not used.isdisjoint(keys):
        raise ValueError("Multiple records target the same physical operation")
    return keys


def _bindings(records, units, allowed, aliases, actual=False):
    result = {}
    for index, row in enumerate(records):
        if actual and row["state"] not in ("running", "completed"):
            continue
        keys = _record_targets(row, units, allowed, aliases, result.keys(), actual)
        result.update((key, (index, row)) for key in keys)
    return result


def _assign(tasks, locations, bindings, calendar, resources):
    for location, (index, row) in bindings.items():
        key = locations.get(location)
        if key not in tasks or tasks[key].actual:
            continue  # A historical APS row cannot create or reschedule past work.
        task = tasks[key]
        group = tuple(row.get("resource_ids", ()))
        if set(group) - resources.keys() or len(set(group)) != len(group):
            raise ValueError("Allocation references unknown or duplicate resources")
        if group:
            if not any(set(c).issubset(group) for c in task.choices):
                raise ValueError("Allocation does not cover the operation's required resources")
            task.choices = (group,)
        stamp = row.get("starts_at")
        task.release = second(stamp, calendar.origin) if stamp else calendar.shift + (row.get("start_s") or 0)
        task.sequence = index


def _lock_assignments(tasks, locations, actuals, approved, resources):
    for location, (_, record) in actuals.items():
        task = tasks[locations[location]]
        task.actual = record
        ids = tuple(task.actual.get("resource_ids") or
                    ([task.actual["resource_id"]] if task.actual.get("resource_id") else []))
        known = tuple(approved[location][1].get("resource_ids", ())) if location in approved else ()
        options = [group for group in task.choices if set(ids) <= set(group)]
        if known and set(ids) <= set(known) and any(set(g) <= set(known) for g in options):
            task.resources = known
        elif ids and (set(ids) in [set(g) for g in options] or not options):
            task.resources = ids
        elif ids and len(options) == 1:
            task.resources = options[0]
        else:
            raise ValueError("MES actual has an ambiguous or missing resource assignment")
        if set(task.resources) - resources.keys():
            raise ValueError("MES actual references an unknown resource")


def route_bindings(snapshot, units, ops):
    aliases = delegated_visits(snapshot, units)
    routes = {tuple(u["route"]) for u in units.values()}
    ancestry = {route: _ancestry(route, ops) for route in routes}
    allowed = {uid: ancestry[tuple(unit["route"])] for uid, unit in units.items()}
    actuals = _bindings(snapshot.get("executions", ()), units, allowed, aliases, actual=True)
    return aliases, allowed, actuals


def routing(snapshot, allocations, calendar):
    units = {u["unit_id"]: u for u in snapshot["units"]}
    resources = {r["resource_id"]: r for r in snapshot["resources"]}
    ops = {o["operation_id"]: o for o in snapshot["processes"]["operations"]}
    flow = snapshot["plant"]["planning_model"] == "flow_sequence"
    # Protocol flow lines name their physical stage by role. Native multiplexed
    # equipment graphs can provide only equipment/tool roles and a route order.
    stages = {o.get("_definition", op) for op, o in ops.items()}
    stage_lines = flow and ("protocol_version" in snapshot or any(r.get("role") in stages for r in resources.values()))
    choices = {op: _choices(spec, resources, stage_lines) for op, spec in ops.items()}
    endpoints = {op: frozenset(r for group in groups for r in group) for op, groups in choices.items()}
    aliases, allowed, actuals = route_bindings(snapshot, units, ops)
    history = defaultdict(list)
    for uid, op in actuals:
        if op not in units[uid]["route"]:
            history[uid].append(op)
    tasks, locations = {}, {}
    for uid, unit in units.items():
        for op in (*unit["route"], *history[uid]):
            if (uid, op) not in aliases:
                task = Task(unit, ops[op], choices[op], endpoints[op], sequence=len(allocations) + len(tasks))
                if task.key in tasks:
                    raise ValueError(f"Duplicate operation instance in order: {task.key}")
                tasks[task.key] = task
                locations[task.location] = task.key
    joins = {}
    for kit in snapshot.get("assemblies", ()):
        children = joins[kit["parent_unit_id"], kit["operation_id"]] = defaultdict(list)
        for slot in kit["slots"]:
            for uid in slot["bound_unit_ids"]:
                for token in units[uid]["route"]:
                    children[snapshot.get("_definitions", {}).get(token, token)].append((uid, token))
    _attach_edges(tasks, locations, units, aliases, ops, flow, joins)
    bind_buffer_transfers(tasks, snapshot.get("buffers", ()))
    if actuals:
        approved = _bindings(snapshot.get("schedules", ()), units, allowed, aliases)
        _lock_assignments(tasks, locations, actuals, approved, resources)
    _assign(tasks, locations, _bindings(allocations, units, allowed, aliases), calendar, resources)
    return tasks, locations, units, resources
