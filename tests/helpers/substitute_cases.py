"""Physical substitute slots and an independently constructed bounded kitting problem."""

from copy import deepcopy
from dataclasses import replace

from tests.fakes.coverage_cases import stamp
from tests.helpers.marriage_cases import assembly_problem, marriage_view
from tests.helpers.oracle_kitting import SubstituteKit


def substitute_view(model, tier="A", *, mounted=False):
    view = marriage_view(model, lag=1)
    kit, = view["assemblies"]
    del kit["binding_policy"]
    kit["kitting_ready"] = False
    slot = kit["slots"][0]
    battery = view["units"][0]
    if tier == "A":
        slot["bound_unit_ids"] = []
        battery["parent_unit_id"] = None
    else:
        spare = dict(deepcopy(battery), unit_id="spare", parent_unit_id=None)
        view["units"].append(spare)
        battery["status"] = "hold"
        if tier == "B":
            slot["binding_policy"] = "rebindable"
    if mounted:
        view["executions"] = [dict(execution_id="marriage-in-progress", order_id="ORDER-B", unit_id="VIN",
                                   operation_id="marriage", resource_id="JOIN", state="running", completed_quantity=0,
                                   starts_at=stamp(view, 4), ends_at=stamp(view, 6), actual_starts_at=stamp(view, 4))]
    return view


def confirm_binding(view, proposal):
    """Model an external MES publishing both halves of its binding on a new revision."""
    fresh = deepcopy(view)
    kit = next(r for r in fresh["assemblies"] if (r["parent_unit_id"], r["operation_id"])
               == (proposal["parent_unit_id"], proposal["operation_id"]))
    slot = next(s for s in kit["slots"] if s["slot_id"] == proposal["slot_id"])
    old = set(slot["bound_unit_ids"])
    slot["bound_unit_ids"] = list(proposal["proposed_bound_unit_ids"])
    for unit in fresh["units"]:
        if unit["unit_id"] in slot["bound_unit_ids"]:
            unit["parent_unit_id"] = kit["parent_unit_id"]
        elif unit["unit_id"] in old:
            unit["parent_unit_id"] = None
    kit["kitting_ready"] = True
    fresh["revisions"]["planning:spec"] = "confirmed-mes-binding"
    fresh["snapshot_id"] += "-confirmed"
    return fresh


def substitute_problem(view):
    base = assembly_problem(view)
    by_uid = {u["unit_id"]: u for u in view["units"]}
    units = tuple(replace(u, subassembly=by_uid[u.id]["unit_kind"] == "subassembly") for u in base.units)
    slots = []
    wires = ((binding, slot) for binding in view["assemblies"] for slot in binding["slots"])
    for rule, (binding, slot) in zip(base.kitting.slots, wires, strict=True):
        started = any(r.get("unit_id") == rule.parent and r["operation_id"] == binding["operation_id"]
                      and r.get("actual_starts_at") for r in view["executions"])
        slots.append(replace(rule, policy=slot.get("binding_policy", binding.get("binding_policy")), started=started))
    return replace(base, units=units, kitting=SubstituteKit(tuple(slots), base.kitting.final_tasks))
