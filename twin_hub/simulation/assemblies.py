"""Match explicitly bound, compatible and physically arrived components at marriage."""


class Assemblies:
    def __init__(self, snapshot):
        self.units = {u["unit_id"]: u for u in snapshot.get("units", ())}
        self.kits = {(kit["parent_unit_id"], kit["operation_id"]): kit
                     for kit in snapshot.get("assemblies", ())}
        self._check_structure(snapshot)
        self.destinations = {child: key for key, kit in self.kits.items() for slot in kit["slots"]
                             for child in slot["bound_unit_ids"]}

    def _check_structure(self, snapshot):
        if len(self.units) != len(snapshot["units"]) or len(self.kits) != len(snapshot.get("assemblies", ())):
            raise ValueError("assembly_kitting: duplicate unit or marriage operation")
        for uid in self.units:
            path = set()
            parent = uid
            while parent:
                if parent in path or parent not in self.units:
                    raise ValueError(f"subassembly_routing: cyclic or missing parent of {uid}")
                path.add(parent)
                parent = self.units[parent].get("parent_unit_id")
        bound = set()
        for (uid, stage), kit in self.kits.items():
            if uid not in self.units or stage not in self.units[uid]["route"]:
                raise ValueError(f"assembly_kitting: invalid marriage operation on {uid}")
            slots = set()
            for slot in kit["slots"]:
                ids = slot["bound_unit_ids"]
                if (slot["slot_id"] in slots or type(slot["quantity"]) is not int or slot["quantity"] < 1
                        or len(ids) > slot["quantity"] or len(set(ids)) != len(ids) or bound.intersection(ids)):
                    raise ValueError(f"assembly_kitting: duplicate bound component or invalid slot {slot['slot_id']}")
                slots.add(slot["slot_id"])
                bound.update(ids)

    def parent_operation(self, child_id):
        return self.destinations.get(child_id)

    def children(self, unit_id, operation_id):
        kit = self.kits.get((unit_id, operation_id), {})
        return tuple(uid for slot in kit.get("slots", ()) for uid in slot["bound_unit_ids"])

    def missing(self, unit_id, operation_id, completed_units):
        kit = self.kits.get((unit_id, operation_id))
        if not kit:
            return []
        missing = []
        for slot in kit["slots"]:
            compatible_types = set(slot["compatible_types"])
            absent = []
            for uid in slot["bound_unit_ids"]:
                child = self.units.get(uid, {})
                compatible = (child.get("unit_kind") == "subassembly" and child.get("parent_unit_id") == unit_id
                              and child.get("status") == "normal"
                              and child.get("attributes", {}).get("item_id") in compatible_types)
                arrived = uid in completed_units or (kit["kitting_ready"] and not child.get("route"))
                if not compatible or not arrived:
                    absent.append(uid)
            shortage = slot["quantity"] - len(slot["bound_unit_ids"]) + len(absent)
            if shortage:
                missing.append(dict(parent_unit_id=unit_id, operation_id=operation_id, slot_id=slot["slot_id"],
                                    compatible_types=sorted(compatible_types), missing_unit_ids=absent,
                                    missing_quantity=shortage))
        return missing

    def limits(self, task):
        kit = self.kits.get(task.location, {})
        for slot in kit.get("slots", ()):
            sources = (kit, slot, task.spec, task.spec.get("parameters", {}))
            lag = max(row.get(key, 0) for row in sources for key in ("transfer_lag_s", "min_lag_s"))
            waits = [row["max_wait_s"] for row in sources if row.get("max_wait_s") is not None]
            for child in slot["bound_unit_ids"]:
                yield child, slot["slot_id"], lag, min(waits, default=None)

    def clocks(self, track, task):
        for child, slot, lag, limit in self.limits(task):
            terminal = track.terminal_visits.get(child)
            complete = terminal.end if terminal else track.calendar.shift
            if limit is not None and terminal:
                lag = max(lag, terminal.spec.get("min_lag_s", 0))
            if complete is not None:
                yield dict(unit_id=task.unit["unit_id"], operation_id=task.spec["operation_id"], slot_id=slot,
                           child_unit_id=child, child_end_s=complete, min_lag_s=lag, max_wait_s=limit)

    def readiness(self, track, task):
        missing = self.missing(*task.location, track.complete)
        if missing:
            return "marriage_wait", missing, None
        for row in self.clocks(track, task):
            wait = track.now - row["child_end_s"]
            if row["max_wait_s"] is not None and wait > row["max_wait_s"]:
                return "marriage_wait", [dict(row, reason="max_wait_s")], None
            if wait < row["min_lag_s"]:
                return "marriage_wait", [row], row["child_end_s"] + row["min_lag_s"]
        return None

    def violations(self, track):
        failures = []
        for task in track.tasks.values():
            if task.location not in self.kits:
                continue
            if missing := self.missing(*task.location, set(self.units)):
                failures.extend(dict(rule="component_shortage", **row) for row in missing)
            for row in self.clocks(track, task):
                at = task.start if task.start is not None else track.now
                wait = at - row["child_end_s"]
                expired = row["max_wait_s"] is not None and wait > row["max_wait_s"]
                if expired or (task.start is not None and wait < row["min_lag_s"]):
                    failures.append(dict(rule="assembly_kitting", reason="max_wait_s" if expired else "min_lag_s",
                                         start_s=task.start, wait_s=wait, **row))
        return failures
