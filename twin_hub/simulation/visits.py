"""Bind route references to individual visits before simulating a frozen cut."""

from collections import defaultdict

from southbound_kit.mock_receiver.topology import catalog, route_visits
from southbound_kit.mock_receiver.wire import operation_instance_id as default_id


def _enhanced(row):
    return bool(row.get("operation_instances") or row.get("route_version") or row.get("visit_index", 1) != 1
                or row.get("operation_instance_id") and row["operation_instance_id"] != default_id(
                    row["operation_id"], row.get("unit_id", "")))


class _Visits:
    def __init__(self, snapshot):
        original = snapshot["processes"]["operations"]
        refs, definitions = catalog(original)
        self.operations = {op: specs[0] for op, specs in definitions.items()}
        self.identities, self.history = {}, {}
        self.units, self.by_order = {}, defaultdict(list)
        for unit in snapshot["units"]:
            uid = unit["unit_id"]
            entries = route_visits(unit, refs, definitions)
            route = []
            for spec, identity in entries:
                token = identity["operation_instance_id"]
                if token in self.operations:
                    token = f"visit/{len(self.operations)}/{uid}"
                while token in self.operations:
                    token += "/"
                route.append(token)
                self.identities[token] = identity
                self.operations[token] = dict(spec, operation_id=token, _definition=identity["operation_id"],
                                              _instance_id=identity["operation_instance_id"])
            for i, (spec, identity) in enumerate(entries):
                preds = []
                for pred in spec["predecessor_ids"]:
                    # Prefer the latest preceding instance of a definition on this route.
                    prior = [k for k in route[:i] if pred in (self.identities[k]["operation_id"],
                                                              self.identities[k]["operation_instance_id"])]
                    preds.append(prior[-1] if prior else pred)
                if i and any(v["visit_index"] > 1 for _, v in entries):
                    preds.append(route[i - 1])
                self.operations[route[i]]["predecessor_ids"] = list(dict.fromkeys(preds))
            explicit = [token for token, ref, (_, ident) in zip(route, unit["route"], entries)
                        if ref == ident["operation_instance_id"] and ref != ident["operation_id"]]
            self.units[uid] = dict(unit, route=route, _declared_instance_route=bool(explicit), _declared_tokens=explicit)
            self.by_order[unit["order_id"]].append(uid)

    def matching(self, row, uid, *, selector=False, actual=False):
        supplied = row.get("operation_instance_id")
        visit = row.get("visit_index")
        base = row["operation_id"]
        version = row.get("route_version")
        return [key for key in self.units[uid]["route"] if (
            (i := self.identities[key])["operation_id"] == base
            and (not supplied or supplied == i["operation_instance_id"] or
                 not row.get("unit_id") and supplied == default_id(base, "", visit or 1))
            and (visit is None and (selector or supplied) or i["visit_index"] == (visit or 1))
            and (actual or not version or i["route_version"] == version or self.history.get(key, {}).get("route_version") == version))]

    def records(self, rows, *, executions=False):
        result = []
        for row in rows:
            uids = [row["unit_id"]] if row.get("unit_id") else self.by_order[row["order_id"]]
            actual = executions and row.get("state") in ("running", "completed")
            candidates = [(uid, token) for uid in uids for token in self.matching(row, uid, actual=actual)]
            if not candidates:
                if _enhanced(row) or any(self.identities[k]["operation_id"] == row["operation_id"]
                                         for uid in uids for k in self.units[uid]["route"]):
                    raise ValueError(f"Record does not match an operation instance: {row['operation_id']}")
                result.append(dict(row))  # Historical predecessor outside the remaining route.
                continue
            limit = row.get("quantity") or row.get("completed_quantity") or len(candidates)
            for uid, token in candidates[:limit]:
                if actual and "route_version" in row:
                    self.history[token] = dict(self.identities[token], route_version=row["route_version"])
                result.append(dict(row, operation_id=token, unit_id=uid))
        return result

    def assemblies(self, assemblies):
        result = []
        for row in assemblies:
            keys = self.matching(row, row["parent_unit_id"], selector=True)
            if len(keys) != 1:
                raise ValueError("An assembly binding needs an unambiguous parent operation instance")
            result.append(dict(row, operation_id=keys[0]))
        return result


def prepare_visits(snapshot, allocations):
    units = snapshot["units"]
    records = (*snapshot.get("executions", ()), *snapshot.get("schedules", ()), *allocations, *snapshot["processes"]["operations"])
    if not any(_enhanced(r) for r in records) and not any(
            _enhanced(u) or len(u["route"]) != len(set(u["route"])) for u in units):
        return snapshot, allocations, {}
    visits = _Visits(snapshot)
    frozen = dict(snapshot, units=list(visits.units.values()), executions=visits.records(snapshot.get("executions", ()), executions=True),
                  schedules=visits.records(snapshot.get("schedules", ())), assemblies=visits.assemblies(snapshot.get("assemblies", ())),
                  _definitions={k: i["operation_id"] for k, i in visits.identities.items()},
                  _instances={k: i["operation_instance_id"] for k, i in visits.identities.items()},
                  processes=dict(snapshot["processes"], operations=list(visits.operations.values())))
    return frozen, visits.records(allocations), visits.identities | visits.history


def identify_evidence(track, identities):
    def identify(row):
        op = row.get("operation_id")
        if op in identities:
            row.update(identities[op])
        elif op and not row.get("operation_instance_id") and (uid := row.get("unit_id")):
            row.update(operation_instance_id=default_id(op, uid), visit_index=1, route_version="")
        for detail in row.get("details", ()):
            if isinstance(detail, dict) and detail.get("operation_id") in identities:
                detail.update(identities[detail["operation_id"]])

    for group in ("operations", "events", "waits", "reservations", "intervals", "terminal_intervals",
                  "terminal_reservations", "violations"):
        for row in track[group]:
            identify(row)
    return track
