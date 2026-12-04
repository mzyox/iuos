"""Narrow site-local MES binding gateway. No network, discovery or automatic activation."""

from copy import deepcopy

from .southbound_client import validate_wire


def _require(condition, message):
    if not condition:
        raise ValueError(message)


class ERPNextBindingAdapter:
    """The trusted gateway owns Frappe transactions. Reads must use a fresh committed cut."""

    def __init__(self, plant_namespace, gateway):
        self.plant = plant_namespace
        self._gateway = gateway

    def snapshot(self):
        view = deepcopy(self._gateway.snapshot(self.plant))
        _require(view["plant_namespace"] == self.plant, "Assembly authority returned a foreign plant")
        return view

    def lookup(self, idempotency_key):
        receipt = self._gateway.lookup(self.plant, idempotency_key)
        return self._check(receipt, idempotency_key) if receipt is not None else None

    def _check(self, receipt, key):
        _require(receipt["plant_namespace"] == self.plant and receipt["target"] == "assembly_binding"
                 and receipt["idempotency_key"] == key, "Incorrect assembly receipt scope")
        before, after = receipt["before_revisions"], receipt["after_revisions"]
        value = receipt["value"]
        order = "order:" + value["order_id"]
        keys = {order, "assembly:" + value["operation_instance_id"] + "/" + value["slot_id"],
                "unit:" + value["new_child_unit_id"]}
        if value["previous_child_unit_id"]:
            keys.add("unit:" + value["previous_child_unit_id"])
        _require(receipt["action"] in {"commit", "compensate"} and set(before) == set(after) == keys
                 and all(before[k] and after[k] and (before[k] == after[k]) == (k == order) for k in keys),
                 "Incorrect assembly revision change")
        return deepcopy(receipt)

    def commit(self, request):
        validate_wire("1.1", "commit", request)
        _require(request["plant_namespace"] == self.plant and request["target"] == "assembly_binding",
                 "Unexpected MES write scope")
        reply = self._check(self._gateway.commit(deepcopy(request)), request["idempotency_key"])
        _require(reply["action"] == "commit" and reply["value"] == request["payload"]
                 and reply["before_revisions"] == request["expected_revisions"], "Unexpected MES commit evidence")
        return reply

    def compensate(self, request_id, idempotency_key):
        reply = self._check(self._gateway.compensate(self.plant, request_id, idempotency_key), idempotency_key)
        _require(reply["action"] == "compensate" and reply["reverses"] == request_id,
                 "Unexpected MES compensation evidence")
        return reply

    def readback(self, receipt):
        _require(self.lookup(receipt["idempotency_key"]) == receipt, "Receipt does not match the MES ledger")
        state = self.snapshot()
        value = receipt["value"]
        key = "assembly:" + value["operation_instance_id"] + "/" + value["slot_id"]
        old, new = value["previous_child_unit_id"], value["new_child_unit_id"]
        expected = {key, "order:" + value["order_id"], "unit:" + new}
        if old:
            expected.add("unit:" + old)
        after = receipt["after_revisions"]
        _require(set(after) == expected and all(state["revisions"][k] == after[k] for k in expected),
                 "Changed MES revision during read-back")
        visit, = [r for r in state["assemblies"] if r["operation_instance_id"] == value["operation_instance_id"]]
        slot, = [r for r in visit["slots"] if r["slot_id"] == value["slot_id"]]
        if receipt["action"] == "commit":
            fact, = [f for f in state["assembly_bindings"] if f["value"] == value]
            _require(not fact["actual_locked"] and fact["revision"] == after[key], "Incorrect assembly fact")
            bound, released = new, old
        else:
            bound, released = old, new
        _require(visit["parent_unit_id"] == value["unit_id"] and visit["operation_id"] == value["operation_id"]
                 and all(visit[k] == value[k] for k in ("order_id", "route_version", "visit_index"))
                 and slot["bound_unit_ids"] == ([bound] if bound else []) and slot["quantity"] == 1
                 and slot["compatible_types"] == [value["compatible_family"]] and not slot["actual_locked"],
                 "Incorrect parent slot read-back")
        for uid, owner in ((bound, value["unit_id"]), (released, None)):
            if uid:
                child = state["children"][uid]
                _require(child["parent_unit_id"] == owner and child["slot_key"] == (key if owner else None)
                         and child["family"] == value["compatible_family"], "Incorrect child ownership read-back")
        return state
