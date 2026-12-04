"""Trusted site-local Work Order reservation gateway, with independent committed reads."""

from copy import deepcopy

from .southbound_client import validate_wire


def _require(ok):
    if not ok:
        raise ValueError("Invalid ERPNext inventory reservation evidence")


def _lot(value):
    _require(all(type(value[k]) is int and value[k] > 0 for k in ("quantity", "visit_index")))
    return "inventory:" + "/".join(value[k] for k in ("warehouse_id", "material_id", "lot_id"))


class ERPNextReservationAdapter:
    def __init__(self, plant_namespace, gateway):
        self.plant = plant_namespace
        self._gateway = gateway

    def snapshot(self):
        view = deepcopy(self._gateway.snapshot(self.plant))
        _require(view["plant_namespace"] == self.plant)
        claimed, ids = set(), set()
        for key, lot in view["lots"].items():
            _require(key in view["revisions"] and all(type(lot[k]) is int and lot[k] >= 0
                     for k in ("available", "on_hand", "reserved", "blocked")))
            _require(lot["available"] + lot["blocked"] + lot["reserved"] == lot["on_hand"])
        for fact in view["inventory_reservations"]:
            key, rid = _lot(fact["value"]), fact["reservation_id"]
            _require(key in view["lots"] and key not in claimed and rid and rid not in ids
                     and fact["revision"] == view["revisions"][key])
            _require(type(fact["remaining_quantity"]) is int and
                     fact["value"]["quantity"] == fact["remaining_quantity"] <= view["lots"][key]["reserved"])
            claimed.add(key)
            ids.add(rid)
        return view

    def _check(self, reply, key):
        _require(reply["plant_namespace"] == self.plant and reply["target"] == "inventory_reservation"
                 and reply["idempotency_key"] == key and type(reply["created"]) is bool
                 and isinstance(reply["reservation_id"], str) and reply["reservation_id"].strip())
        value = reply["value"]
        order, lot = "order:" + value["order_id"], _lot(value)
        before, after = reply["before_revisions"], reply["after_revisions"]
        _require(set(before) == set(after) == {order, lot} and before[order] == after[order]
                 and before[lot] != after[lot] and all(isinstance(v, str) and v for v in (*before.values(), *after.values())))
        _require((reply["action"] == "commit" and reply["reverses"] is None)
                 or (reply["action"] == "compensate" and reply["reverses"] and reply["reverses"] != key))
        return deepcopy(reply)

    def lookup(self, idempotency_key):
        result = self._gateway.lookup(self.plant, idempotency_key)
        return self._check(result, idempotency_key) if result is not None else None

    def commit(self, request):
        validate_wire("1.1", "commit", request)
        _require(request["plant_namespace"] == self.plant and request["target"] == "inventory_reservation")
        reply = self._check(self._gateway.commit(deepcopy(request)), request["idempotency_key"])
        _require(reply["action"] == "commit" and reply["value"] == request["payload"]
                 and reply["before_revisions"] == request["expected_revisions"])
        return reply

    def compensate(self, request_id, idempotency_key):
        original = self.lookup(request_id)
        _require(original and original["action"] == "commit")
        reply = self._check(self._gateway.compensate(self.plant, request_id, idempotency_key), idempotency_key)
        _require(reply["action"] == "compensate" and reply["reverses"] == request_id
                 and reply["before_revisions"] == original["after_revisions"]
                 and all(reply[k] == original[k] for k in ("reservation_id", "value", "created")))
        return reply

    def readback(self, receipt):
        _require(self.lookup(receipt["idempotency_key"]) == receipt)
        state = self.snapshot()
        _require(all(state["revisions"][k] == v for k, v in receipt["after_revisions"].items()))
        value, rid = receipt["value"], receipt["reservation_id"]
        facts = [f for f in state["inventory_reservations"] if f["reservation_id"] == rid or _lot(f["value"]) == _lot(value)]
        if receipt["action"] == "commit" or not receipt["created"]:
            _require(len(facts) == 1 and facts[0]["reservation_id"] == rid and facts[0]["value"] == value)
        else:
            _require(not facts and state["lots"][_lot(value)]["available"] >= value["quantity"])
        return state

