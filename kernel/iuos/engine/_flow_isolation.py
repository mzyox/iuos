"""Project physical flow quarantine into admitted work and frozen resource occupancy."""

from collections import Counter, defaultdict
from copy import copy
from dataclasses import replace
from itertools import combinations
from time import monotonic

from iuos.domain.solver_status import sufficient_conflict
from iuos.domain.unit_isolation import demand_shortfalls
from ._execution_windows import locked_window, rolling_window, shift_anchor, shift_second
from ._strategy import CoverageError
from ._stable_branches import BranchBounds


class Isolation:
    def __init__(self, scene, executions=(), as_of=None):
        self.scene = scene
        self.as_of = as_of
        self.units = {u["id"]: u for u in scene["units"]}
        if len(self.units) != len(scene["units"]):
            raise ValueError("Flow scene has duplicate unit IDs")
        executions = tuple(self._bound_record(r) for r in executions)
        self.excluded = {uid for uid, u in self.units.items() if u.get("status", "normal") != "normal"}
        self.stations, self.buffers = defaultdict(list), defaultdict(list)
        self.pool, self.required, self.shortfall = defaultdict(list), {}, []
        self.history = set()
        self.material_visits = []
        self.setups = defaultdict(list)
        self.slot_records = tuple(r for r in executions if r.resource_id in scene.get("resource_slots", {})
                                  and r.assignment_locked())
        self.windows, self.quota = [], Counter()
        self.executions = []
        self.finished = {r.unit_id for r in executions if r.state == "completed" and
                         scene["lines"].get(r.resource_id, {}).get("stage") == scene["stages"][-1]}
        self._locations()
        self._orders()
        self._history(executions, as_of)

    def _bound_record(self, record):
        if not record.unit_id and record.visit_index == 1:
            stage = self.scene["lines"].get(record.resource_id, {}).get("stage")
            if stage and record.operation_id.startswith(stage + "/"):
                uid = record.operation_id[len(stage) + 1:]
                if uid in self.units and self.units[uid]["order"] == record.order_id:
                    return replace(record, unit_id=uid)
        return record

    def _locations(self):
        unsupported = []
        for uid, unit in self.units.items():
            if uid not in self.excluded:
                self.pool[unit["order"]].append(uid)
                continue
            if unit["status"] not in ("hold", "scrapped"):
                unsupported.append(uid)
                continue
            pos = unit.get("current_position")
            if pos:
                kind, ref = pos["kind"], pos["ref_id"]
                if kind == "station" and ref in self.scene["lines"]:
                    self.stations[ref].append(uid)
                elif kind == "buffer" and ref in self.scene["buffers"]:
                    self.buffers[ref].append(uid)
                else:
                    raise CoverageError("flow_sequence", {"unmapped_unit_position": [uid]})
        if unsupported:
            missing = [uid for uid in unsupported if not self.units[uid].get("operation_instances")]
            reasons = {"unit_rework_repair": sorted(unsupported)}
            if missing:
                reasons["missing_rework_route"] = sorted(missing)
            raise CoverageError("flow_sequence", reasons)

    def _orders(self):
        quantities = {o["id"]: o["quantity"] for o in self.scene["orders"]}
        rows = [dict(unit_id=u["id"], order_id=u["order"], status=u.get("status", "normal")) for u in self.units.values()]
        if any(row["order_id"] not in quantities for row in rows):
            raise ValueError("Flow unit references an unknown order")
        self.shortfall = list(demand_shortfalls(quantities, rows))
        for order in self.scene["orders"]:
            key, requested = order["id"], order["quantity"]
            frozen = [self.units[u] for u in sorted(self.excluded) if self.units[u]["order"] == key]
            normal = len(self.pool[key])
            self.required[key] = min(normal, requested) if frozen else requested

    def _history(self, records, as_of, surplus=()):
        for row in records:
            if (row.unit_id not in self.excluded and row.unit_id not in surplus) or not row.assignment_locked():
                self.executions.append(row)
                continue
            if row.order_id != self.units[row.unit_id]["order"] or row.resource_id not in self.scene["lines"]:
                raise ValueError(f"Unbound isolated execution {row.execution_id}")
            stage = self.scene["lines"][row.resource_id]["stage"]
            if row.operation_id not in (stage, f"{stage}/{row.unit_id}"):
                raise ValueError(f"Isolated execution {row.execution_id} has a conflicting station")
            if row.state == "running" and row.actual_starts_at:
                pos = self.units[row.unit_id].get("current_position")
                if pos and (pos["kind"] != "station" or pos["ref_id"] != row.resource_id):
                    raise CoverageError("flow_sequence", {"unmapped_unit_position": [row.unit_id]})
                if row.unit_id not in self.stations[row.resource_id]:
                    self.stations[row.resource_id].append(row.unit_id)
            a, b = _isolated_window(self.scene, row, as_of)
            self.history.add(row.execution_id)
            if stage == self.scene["stages"][-1]:
                self.material_visits.append(dict(unit=self.units[row.unit_id], stage=stage, start_s=a, end_s=b,
                                                state=row.state))
            if b > 0 and a < self.scene["horizon_s"]:
                if row.resource_id in self.scene.get("resource_slots", {}):
                    self.quota[row.resource_id] += 1
                    continue
                if row.unit_id not in self.stations.get(row.resource_id, ()):
                    self.windows.append((row.resource_id, a, b))
                if self.scene["lines"][row.resource_id]["capacity"] == 1:
                    self._remember_setup(self.setups, row, a, b)
                self.quota[row.resource_id] += 1

    def _remember_setup(self, target, row, start, end, *, slot=None):
        rid = row.resource_id
        unit = self.units[row.unit_id]
        stage = self.scene["lines"][rid]["stage"]
        if stage not in unit["attributes"]:
            raise CoverageError("flow_sequence", {"sequence_setup": [row.execution_id]})
        target[slot or rid].append((start, end, row.unit_id, unit["attributes"][stage], unit.get("options", ())))

    def _initial_settings(self):
        events = {rid: rows.copy() for rid, rows in self.setups.items()}
        for row in self.executions:
            if row.resource_id in events and row.assignment_locked():
                a, b = _isolated_window(self.scene, row, self.as_of)
                if b > 0:
                    self._remember_setup(events, row, a, b)
        return {rid: dict(line, isolated_setup_history=sorted(events[rid])) if rid in events else line
                for rid, line in self.scene["lines"].items()}

    def _slot_projection(self, stations):
        held, events = defaultdict(list), defaultdict(list)
        slots = self.scene.get("resource_slots", {})
        if not slots:
            return {}
        for rid in stations.keys() & slots.keys():
            for uid in stations[rid]:
                sid = self.scene.get("station_slots", {}).get(uid)
                if sid not in slots[rid]:
                    raise CoverageError("flow_sequence", {"unmapped_unit_position": [uid]})
                held[sid].append(uid)
        touched = {r.slot_id for r in self.slot_records if r.execution_id in self.history}
        for row in self.slot_records:
            if row.slot_id in touched:
                a, b = _isolated_window(self.scene, row, self.as_of)
                if b > 0 and a < self.scene["horizon_s"]:
                    self._remember_setup(events, row, a, b, slot=row.slot_id)
        return dict(held_slots={sid: tuple(sorted(ids)) for sid, ids in held.items()},
                    slot_history={sid: sorted(rows) for sid, rows in events.items()})

    def selections(self):
        alternatives = [(key, self.pool[key], qty) for key, qty in self.required.items()
                        if len(self.pool[key]) > qty]
        always = {uid for key, ids in self.pool.items() if len(ids) <= self.required.get(key, len(ids)) for uid in ids}
        def choose(index, chosen):
            if index == len(alternatives):
                yield chosen
                return
            _, ids, qty = alternatives[index]
            finished = self.finished.intersection(ids)
            required, pool = (set(), finished) if len(finished) >= qty else (finished, set(ids) - finished)
            for extra in combinations(sorted(pool), qty - len(required)):
                yield from choose(index + 1, chosen | required | set(extra))
        yield from choose(0, always)

    def admit(self, chosen):
        surplus = self.units.keys() - self.excluded - chosen
        if not surplus:
            return self
        branch = copy(self)
        branch.quota, branch.windows, branch.history = self.quota.copy(), self.windows.copy(), self.history.copy()
        branch.setups = defaultdict(list, {r: list(rows) for r, rows in self.setups.items()})
        branch.stations = defaultdict(list, {r: list(ids) for r, ids in self.stations.items()})
        branch.executions = []
        branch.material_visits = list(self.material_visits)
        branch._history(self.executions, self.as_of, surplus)
        return branch

    def project(self, chosen):
        scene = self.scene
        skip = self.units.keys() - chosen
        if not self.excluded:
            return {key: value for key, value in scene.items() if key not in ("isolated_stations", "isolated_buffers", "isolated_material_visits")}
        buffers = {}
        for name, zone in scene["buffers"].items():
            entries = zone.get("opening_entries_s", {})
            removed = skip.intersection(entries) if entries else {uid for uid in skip if self.units[uid]["initial"] == zone["downstream"]}
            buffers[name] = dict(zone, opening=zone["opening"] - len(removed),
                                 opening_entries_s={u: t for u, t in entries.items() if u not in skip})
        quota = Counter(scene.get("reserved_units", {})) + self.quota
        stations, zones = self.slot_reservations(chosen)
        return dict(scene, isolated_material_visits=self.material_visits, units=[u for u in scene["units"] if u["id"] in chosen], buffers=buffers,
                    orders=[dict(o, quantity=self.required[o["id"]], requested_quantity=o["quantity"]) for o in scene["orders"]],
                    reserved_units=dict(quota), isolated_stations=stations, isolated_buffers=zones,
                    lines=self._initial_settings(), **self._slot_projection(stations))

    def slot_reservations(self, chosen):
        stations = {key: list(ids) for key, ids in self.stations.items()}
        zones = {key: list(ids) for key, ids in self.buffers.items()}
        for uid in self.units.keys() - self.excluded - set(chosen):
            unit = self.units[uid]
            pos = unit.get("current_position")
            if pos:
                slots = stations if pos["kind"] == "station" else zones
                ids = slots.setdefault(pos["ref_id"], [])
                if uid not in ids:
                    ids.append(uid)
            else:
                for name, zone in self.scene["buffers"].items():
                    if uid in zone.get("opening_entries_s", {}) or unit["initial"] == zone["downstream"]:
                        zones.setdefault(name, []).append(uid)
        return stations, zones

    def check_selection(self, seen):
        failures = [f"unit_hold_scrapped: operation scheduled for {u}" for u in sorted(self.excluded & seen)]
        for key, required in self.required.items():
            normal = set(self.pool[key])
            completed = normal & self.finished
            if len(normal & seen) != required or len(completed & seen) != min(len(completed), required):
                failures.append(f"unit_hold_scrapped: {key} requires {required} admitted normal units")
        failures.extend(str(row) for row in self.shortfall)
        return failures


def _isolated_window(scene, row, as_of):
    anchor = shift_anchor(scene)
    if row.state == "running" and row.actual_starts_at and not row.actual_ends_at and not row.ends_at:
        start = shift_second(row.actual_starts_at, anchor)
        if as_of and start > shift_second(as_of, anchor):
            raise ValueError(f"Isolated MES execution starts after the cut: {row.execution_id}")
        return start, scene["horizon_s"]
    a, b = rolling_window(row, as_of) if as_of else locked_window(row)
    return shift_second(a.isoformat(), anchor), shift_second(b.isoformat(), anchor)


def isolated_schedule(solve, policy, as_of, objective, horizon, soft, limit, feasibility_only):
    start = monotonic()
    best, failures = None, []
    bounds, exhausted = BranchBounds(), True
    complete = freeze_proven = True
    for chosen in policy.selections():
        remaining = max(0.0, limit - (monotonic() - start))
        if remaining <= 0:
            exhausted = complete = freeze_proven = False
            break
        branch = policy.admit(chosen)
        candidate = solve(branch.project(chosen), remaining, branch)
        status = candidate["status"]
        bounds.record(status, candidate.get("lexicographic_stages", ()))
        if status in ("FEASIBLE", "OPTIMAL"):
            if best is None or _score(candidate, objective) < _score(best, objective):
                best = candidate
            if feasibility_only and objective != "reschedule_stable" and not best.get("frozen_violations_count", 0):
                return best
        elif status == "MODEL_INVALID":
            return candidate
        else:
            failures.append(candidate["infeasibility_explanation"])
            freeze_proven &= status == "INFEASIBLE"
        complete &= status in ("OPTIMAL", "INFEASIBLE")
    if best is not None and objective == "reschedule_stable":
        status, stages = bounds.merge(best["_incumbent_objectives"], best["lexicographic_stages"], exhausted)
        return dict(best, status=status, lexicographic_stages=stages, objective_bound=stages[-1]["best_bound"])
    if best is not None and (freeze_proven or not best.get("frozen_violations_count", 0)):
        if not complete:
            best.update(status="FEASIBLE", objective_bound=None)
        return best
    reason = sufficient_conflict([dict(constraint="unit_admission", object_id=policy.scene["plant_namespace"],
                                       alternatives=failures)], "exhaustive_unit_admission") if complete else {}
    if len(failures) == 1 and complete:
        return candidate
    return empty_result(policy, as_of, objective, horizon, soft, "INFEASIBLE" if complete else "UNKNOWN", reason)


def _score(result, objective):
    if objective == "reschedule_stable":
        return result["_incumbent_objectives"]
    finish, cost = result["makespan_s"], result["total_cost"]
    secondary = (finish, cost) if objective == "makespan" else (cost, finish)
    return result.get("frozen_violations_count", 0), result["total_tardiness_s"], *secondary


def empty_result(policy, as_of, objective, horizon, soft, status, reason):
    from ._flow_model import FLOW_GOALS
    return dict(allow_tardiness=soft, tardiness_s={}, total_tardiness_s=0, status=status,
                infeasibility_explanation=reason, goal=FLOW_GOALS[objective], objective_value=None,
                objective_bound=None, solver_seconds=0.0, horizon_s=horizon, as_of=as_of,
                makespan_s=None, total_cost=None, stages={})
