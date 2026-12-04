"""Narrow v1.1 discrete replay profile. One processing interval per whole order."""

from collections import defaultdict
from math import isfinite

from twin_hub.common import second

from .discrete_intake import Intake
from .routing import _choices
from .sequence import Sequence


def extensions(cut):
    if cut.get("protocol_version") != "1.1" or cut["plant"]["planning_model"] != "discrete_job_shop":
        return False
    process = cut["processes"]
    return (any(b.get("intake_window_s") or b.get("intake_limit") for b in cut.get("buffers", ()))
            or any("resource_cycle_s" in op.get("parameters", {}) for op in process["operations"])
            or any(v.get("duration_s") or v.get("cost") for a in process.get("sequence_setup", {}).values()
                   for b in a.values() for v in b.values()))


def _orders(cut):
    groups = defaultdict(list)
    for u in cut["units"]:
        if (u.get("unit_kind", "primary") != "primary" or u["status"] != "normal" or u.get("current_position")
                or u.get("operation_instances") or len(set(u["route"])) != len(u["route"])):
            raise ValueError("Aggregate discrete replay requires unambiguous normal primary routes")
        groups[u["order_id"]].append(u)
    sizes = {o["order_id"]: o["quantity"] for o in cut["orders"]}
    if (sizes.keys() != groups.keys() or len({u["unit_id"] for u in cut["units"]}) != len(cut["units"])
            or any(type(q) is not int or q != len(groups[k]) for k, q in sizes.items())):
        raise ValueError("Discrete quantity is not uniquely witnessed by physical pieces")
    for rows in groups.values():
        rows.sort(key=lambda row: row["unit_id"])
        if len({tuple(u["route"]) for u in rows}) != 1:
            raise ValueError("Nonuniform order routes")
    return groups


def _cycles(spec, choices, resources):
    if "resource_cycle_s" not in spec.get("parameters", {}):
        return
    cycles = spec["parameters"]["resource_cycle_s"]
    primaries = [{r for r in group if resources[r]["dimension"] == "equipment"} for group in choices]
    roles = spec["required_roles"]
    if (not roles or len(roles) != len(set(roles)) or not isinstance(cycles, dict) or not primaries
            or any(len(ids) != 1 for ids in primaries) or cycles.keys() != set.union(*primaries)
            or any(type(v) is not int or not 0 < v < 2**62 for v in cycles.values())):
        raise ValueError("Cycle map must name every eligible primary equipment resource exactly once")


def _setups(cut, groups, choices, resources):
    for stage, matrix in cut["processes"].get("sequence_setup", {}).items():
        if not any(v.get("duration_s") or v.get("cost") for b in matrix.values() for v in b.values()):
            continue
        options = choices.get(stage, ())
        if len(options) != 1 or len(options[0]) != 1:
            raise ValueError("Discrete setup requires one dedicated primary machine")
        rid, = options[0]
        r = resources[rid]
        if (r["dimension"] != "equipment" or r["capacity"] != 1 or not r.get("initial_setup") or r.get("shared_setup")
                or any(rid in g for name, groups_ in choices.items() if name != stage for g in groups_)):
            raise ValueError("Unsupported shared or parallel changeover")
        targets = set()
        for units in groups.values():
            if stage in units[0]["route"]:
                labels = {u["attributes"].get(stage) for u in units}
                if len(labels) != 1 or not all(labels):
                    raise ValueError("Missing or inconsistent setup family")
                targets.update(labels)
        for source in targets | {r["initial_setup"]}:
            for target in targets:
                row = matrix.get(source, {}).get(target, {})
                if any(type(row.get(k)) is not int or row[k] < 0 for k in ("duration_s", "cost")):
                    raise ValueError("Missing setup duration or price")


def _energy(resource, duration):
    metrics = resource.get("metrics", {})
    power, fixed = metrics.get("power_kw", 0), metrics.get("cycle_cost", 0)
    if any(type(x) not in (int, float) or not isfinite(x) or x < 0 for x in (power, fixed)):
        raise ValueError("Invalid discrete energy metric")
    return round(max(0, power * duration / 3600 + fixed) * 100)


class Discrete(Sequence):
    def __init__(self, cut, allocations):
        super().__init__(cut)
        if (cut.get("topology") or cut.get("assemblies") or self.bounds or self.rules or cut.get("shared_executions")):
            raise ValueError("Unsupported discrete combination")
        self.tables = {k: table for k, table in self.tables.items()
                       if any(c.get("duration_s") or c.get("cost") for m in table.values() for c in m.values())}
        self.groups = _orders(cut)
        self.parts = {units[0]["unit_id"]: [u["unit_id"] for u in units] for units in self.groups.values()}
        specs = cut["processes"]["operations"]
        self.specs = {s["operation_id"]: s for s in specs}
        if len(self.specs) != len(specs):
            raise ValueError("Ambiguous discrete operation")
        choices = {k: _choices(s, self.resources, False) for k, s in self.specs.items()}
        for name, spec in self.specs.items():
            _cycles(spec, choices[name], self.resources)
        _setups(cut, self.groups, choices, self.resources)
        self.intake = Intake(cut, self.groups, choices)
        self.setup, self.energy = {}, {}
        self.approved = {(r["order_id"], r["operation_id"]): r for r in cut.get("schedules", ())}
        for row in (*cut.get("schedules", ()), *allocations):
            op, oid = row["operation_id"], row["order_id"]
            assigned = row.get("resource_ids", ())
            if assigned and not any(sorted(g) == sorted(assigned) for g in choices[op]):
                raise ValueError("Invalid discrete resource group")
            if row.get("quantity") not in (None, len(self.groups[oid])):
                raise ValueError("Partial aggregate operation")
            self.validate_identity(row)
        if len(self.approved) != len(cut.get("schedules", ())):
            raise ValueError("Multiple discrete bookings for the same visit")
        self.check_actuals(cut, choices, allocations)

    def validate_identity(self, row):
        oid, op = row["order_id"], row["operation_id"]
        spec = self.specs[op]
        if (op not in self.groups[oid][0]["route"] or row.get("unit_id", "") != spec.get("unit_id", "")
                or row.get("operation_instance_id", op) != spec.get("operation_instance_id", op)
                or row.get("visit_index", 1) != 1 or type(row.get("visit_index", 1)) is not int
                or row.get("route_version", "") != self.groups[oid][0].get("route_version", spec.get("route_version", ""))):
            raise ValueError("Discrete operation identity differs from its authoritative process")

    def check_actuals(self, cut, choices, allocations):
        hints = {(r["order_id"], r["operation_id"]): r for r in allocations}
        for row in cut.get("executions", ()):
            if row["state"] not in ("running", "completed"):
                continue
            self.validate_identity(row)
            oid, op = row["order_id"], row["operation_id"]
            approved = self.approved.get((oid, op), {})
            group = approved.get("resource_ids", [row["resource_id"]])
            cycles = self.specs[op].get("parameters", {}).get("resource_cycle_s")
            hint = hints.get((oid, op), {})
            if (cycles and row["resource_id"] not in cycles or row["resource_id"] not in group
                    or sorted(hint.get("resource_ids", group)) != sorted(group)
                    or not any(sorted(g) == sorted(group) for g in choices[op])):
                raise ValueError("Unproven locked discrete resource group")
            if row["state"] == "completed" and (type(row.get("completed_quantity")) is not int
                                                  or row["completed_quantity"] != len(self.groups[oid])):
                raise ValueError("Incomplete aggregate MES quantity")

    def check_history(self, track):
        for task in track.tasks.values():
            if not task.actual:
                continue
            end = task.end if task.end is not None else 0
            if task.end is not None and task.start >= end:
                raise ValueError("Invalid completed discrete interval")
            if track.calendar.elapsed_work(task.resources, task.start, end) != end - task.start:
                raise ValueError("Recorded processing intersects equipment or auxiliary downtime")

    def project(self, cut):
        ops = [dict(s, _instance_id=s.get("operation_instance_id", op)) for op, s in self.specs.items()]
        return dict(cut, units=[self.groups[k][0] for k in sorted(self.groups)],
                    processes=dict(cut["processes"], operations=ops))

    def remaining(self, task, worked):
        fact = task.actual
        booked = self.approved.get((fact["order_id"], fact["operation_id"]), {})
        endpoints = [fact.get(k) or booked.get(k) for k in ("starts_at", "ends_at")]
        if not all(endpoints) or fact.get("actual_ends_at"):
            raise ValueError("Incomplete rolling execution")
        duration = second(endpoints[1]) - second(endpoints[0])
        if duration <= 0:
            raise ValueError("Invalid approved duration")
        return duration if duration <= -task.start else duration - worked

    def change(self, task):
        op = task.spec.get("_definition", task.spec["operation_id"])
        key = task.unit["order_id"], op
        if op in self.tables:
            rid = task.resources[0]
            before, after = self.previous[rid], task.unit["attributes"][op]
            entry = self.tables[op][before][after]
            self.setup[key] = dict(setup_from=before, setup_to=after, setup_s=entry["duration_s"], setup_cost=entry["cost"])
        self.energy[key] = 0 if task.actual else sum(_energy(self.resources[r], task.duration()) for r in task.resources)
        return super().change(task)

    def identify(self, trace):
        for row in trace["operations"]:
            key = row["order_id"], row["operation_id"]
            row.update(self.setup.get(key, {}), unit_id=self.specs[key[1]].get("unit_id", ""),
                       energy_cost=self.energy.get(key, 0))
        for group in ("operations", "events", "intervals", "reservations", "terminal_intervals",
                      "terminal_reservations", "waits"):
            for row in trace[group]:
                op = row.get("operation_id")
                if op in self.specs:
                    row["operation_instance_id"] = self.specs[op].get("operation_instance_id", op)
        for claim in trace["material_lot_allocations"]:
            op = claim["operation_id"]
            claim["operation_instance_id"] = self.specs[op].get("operation_instance_id", op)
            if len(self.groups[claim["order_id"]]) > 1:
                claim["unit_id"] = ""
        # Aggregate operations have one resource ledger and a physical event for each witnessed piece.
        trace["events"] = [dict(e, unit_id=uid) for e in trace["events"]
                           for uid in ([e["unit_id"]] if "buffer_id" in e else self.parts[e["unit_id"]])]
        trace["order_members"] = self.parts
        trace["total_cost"] = sum(self.energy.values()) + sum(r["setup_cost"] for r in self.setup.values())
        self.intake.audit(trace)
