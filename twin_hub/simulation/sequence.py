"""Sequence-dependent changeover time and post-run mixing rule evidence."""

from collections import defaultdict
from itertools import groupby


class Sequence:
    def __init__(self, snapshot):
        process = snapshot["processes"]
        self.tables = process.get("sequence_setup", {})
        self.bounds = dict(process.get("run_length_bounds", {}))
        self.rules = process.get("sliding_window_caps", [])
        self.previous = {}
        self.series = defaultdict(list)
        self.resources = {r["resource_id"]: r for r in snapshot["resources"]}
        for row in snapshot["resources"]:
            rid = row["resource_id"]
            self.previous[rid] = row.get("initial_setup", "")
            if row.get("max_run") is not None:
                bound = self.bounds.get(rid, {})
                self.bounds[rid] = dict(minimum=bound.get("minimum", 1),
                                        maximum=min(row["max_run"], bound.get("maximum", row["max_run"])))

    def label(self, task):
        op = task.spec.get("_definition", task.spec["operation_id"])
        attrs = task.unit.get("attributes", {})
        if op in attrs:
            return attrs[op]
        field = task.spec.get("parameters", {}).get("setup_attribute")
        if field:
            return attrs.get(field, "")
        table = self.tables.get(op, {})
        labels = set(table).union(*(changes.keys() for changes in table.values()))
        return next((v for v in attrs.values() if isinstance(v, str) and v in labels), "")

    def durations(self, task, resources):
        label = self.label(task)
        matrix = self.tables.get(task.spec.get("_definition", task.spec["operation_id"]), {})
        roles = task.spec.get("required_roles", [])
        primary = next((rid for rid in resources if roles and roles[0] in
                        (rid, self.resources[rid].get("role"), *self.resources[rid].get("groups", []))),
                       next(iter(resources), None))
        result = {}
        for rid in resources:
            participates = rid == primary or "initial_setup" in self.resources[rid]
            changes = self.tables.get(rid, matrix if participates else {})
            change = changes.get(self.previous[rid], {}).get(label, {})
            result[rid] = change.get("duration_s", 0)
        return result

    def change(self, task):
        label = self.label(task)
        result = self.durations(task, task.resources)
        for rid in task.resources:
            self.previous[rid] = label
            self.series[rid].append((task.unit["unit_id"], label))
        return result

    def violations(self, units, events):
        result = []
        for rid, bounds in self.bounds.items():
            for value, group in groupby(self.series[rid], lambda row: row[1]):
                ids = [uid for uid, _ in group]
                if not bounds["minimum"] <= len(ids) <= bounds["maximum"]:
                    result.append(dict(rule="run_length_bounds", resource_id=rid, value=value, unit_ids=ids))
        departures = [e["unit_id"] for e in events if e["kind"] == "unit_complete" and
                      units[e["unit_id"]].get("unit_kind", "primary") == "primary"]
        return result + window_violations(self.rules, units, departures)


def window_violations(rules, units, departures):
    result = []
    for rule in rules:
        width, limit, option = rule["window"], rule["limit"], rule["option"]
        for start in range(len(departures) - width + 1):
            ids = departures[start:start + width]
            if sum(option in units[uid].get("options", []) for uid in ids) > limit:
                result.append(dict(rule="sliding_window_caps", unit_ids=ids, option=option))
    return result
