"""Physical route checks for independently slotted flow and static assembly trees."""

from graphlib import TopologicalSorter

from southbound_kit.mock_receiver.topology import catalog


def visit_tree(snapshot):
    if snapshot.get("assemblies"):
        return True
    for unit in snapshot["units"]:
        stages = [v["operation_id"] for v in unit.get("operation_instances", ())]
        if unit["status"] in ("repair", "rework") or len(set(stages)) != len(stages):
            return True
    return False


def physical_stages(snapshot):
    refs, definitions = catalog(snapshot["processes"]["operations"])
    by_stage = {spec["operation_id"]: key for key, spec in refs.items() if len(definitions[spec["operation_id"]]) == 1}
    edges = {key: sorted(p if p in refs else by_stage[p] for p in refs[key]["predecessor_ids"])
             for key in sorted(refs)}
    return tuple(dict.fromkeys(refs[key]["operation_id"] for key in TopologicalSorter(edges).static_order()))


def check_kits(snapshot, units):
    for unit in units.values():
        kind, parent = unit.get("unit_kind", "primary"), unit.get("parent_unit_id")
        if kind not in ("primary", "subassembly") or parent and kind != "subassembly":
            raise ValueError("Invalid physical parent or component")
    for kit in snapshot.get("assemblies", ()):
        if not kit["kitting_ready"] or not kit["slots"] or kit["parent_unit_id"] not in units:
            raise ValueError("Incomplete static assembly")
        for slot in kit["slots"]:
            if len(slot["bound_unit_ids"]) != slot["quantity"]:
                raise ValueError("Incomplete component binding")
            for uid in slot["bound_unit_ids"]:
                child = units[uid]
                if (child["unit_kind"] != "subassembly" or child["parent_unit_id"] != kit["parent_unit_id"]
                        or child["attributes"].get("item_id") not in slot["compatible_types"]):
                    raise ValueError("Incompatible physical component")


def check_locked_edges(track):
    """An existing MES start cannot be justified by a future simulated completion."""
    for task in track.tasks.values():
        if not task.actual:
            continue
        params = task.spec.get("parameters", {})
        for pred in task.predecessors:
            before = track.tasks[pred]
            lag = max(task.spec.get("min_lag_s", 0), before.spec.get("min_lag_s", 0) if "max_wait_s" in params else 0)
            if before.end is None or before.end + lag > task.start:
                raise ValueError("MES actual precedes an upstream completion")
        for child in track.kits.children(*task.location):
            terminal = track.terminal_visits.get(child)
            if terminal and terminal.end is None:
                raise ValueError("MES marriage precedes a component completion")
        for row in track.kits.clocks(track, task):
            wait = task.start - row["child_end_s"]
            if wait < row["min_lag_s"] or row["max_wait_s"] is not None and wait > row["max_wait_s"]:
                raise ValueError("MES marriage violates component arrival window")


def resolve_marriages(snapshot):
    """A stage selector may name only one visit. An explicit instance can select a repeat."""
    units = {u["unit_id"]: u for u in snapshot["units"]}
    rows = []
    for kit in snapshot.get("assemblies", ()):
        target = kit["operation_id"]
        visits = [v for v in units[kit["parent_unit_id"]]["operation_instances"]
                  if target in (v["operation_id"], v["operation_instance_id"])]
        if len(visits) != 1:
            raise ValueError("Ambiguous or missing physical marriage visit")
        visit, = visits
        if any(k in kit and kit[k] != value for k, value in visit.items() if k != "operation_id"):
            raise ValueError("Inconsistent explicit marriage visit")
        rows.append(dict(kit, operation_id=visit["operation_id"], operation_instance_id=visit["operation_instance_id"]))
    return dict(snapshot, assemblies=rows)
