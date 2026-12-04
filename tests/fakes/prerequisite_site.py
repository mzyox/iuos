"""Controlled two-target fixture for the prerequisite decision boundary."""

from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

from iuos.domain import CandidatePlan, ScheduledOperation, VerificationCertificate
from iuos.domain.plan_identity import plan_digest
from iuos.domain.execution_capability import CapabilityTable, ExecutionWitness

WMS = "inventory_reservation"
MES = "assembly_binding"


class Site:
    def __init__(self):
        self.log = []
        self.lost = set()
        self.denied = set()
        self.bad_read = set()
        self.events = {}
        self.revisions = {"inventory:W/I/L": "i", "order:O": "o", "assembly:visit/left": "s",
                          "unit:old": "a", "unit:new": "b"}

    def write(self, body, reverse=None):
        key, target = body["idempotency_key"], body["target"]
        action = "compensate" if reverse else "commit"
        self.log.append((action, target))
        if target in self.denied:
            error = ValueError("private site diagnostics")
            error.status = 409
            raise error
        before = body["expected_revisions"]
        assert all(self.revisions[k] == v for k, v in before.items())
        after = {k: v if k.startswith("order:") else v + "+" for k, v in before.items()}
        self.revisions.update(after)
        reply = dict(plant_namespace="plant", idempotency_key=key, target=target, action=action, reverses=reverse,
                     before_revisions=before, after_revisions=after, value=body["payload"], private="site-private")
        if target == WMS:
            reply["reservation_id"] = "sre-1"
        self.events[key] = deepcopy(reply)
        if (action, target) in self.lost:
            raise TimeoutError("site-private")
        return reply

    def undo(self, original, key):
        event = self.events[original]
        return self.write(dict(idempotency_key=key, target=event["target"], payload=event["value"],
                               expected_revisions=event["after_revisions"]), original)

    def readback(self, event):
        if event["target"] in self.bad_read or any(self.revisions[k] != v for k, v in event["after_revisions"].items()):
            raise ValueError("site-private")
        return dict(revisions=dict(self.revisions))

    def ports(self):
        return {k: SimpleNamespace(commit=self.write, compensate=self.undo, lookup=self.events.get, readback=self.readback)
                for k in (WMS, MES)}


def plans(site, kinds=(WMS, MES)):
    operation = ScheduledOperation("O", "join", ("R",), "2026-01-01T09:00:00Z", "2026-01-01T09:01:00Z",
                                   unit_id="P", operation_instance_id="visit", route_version="r")
    allocation = dict(order_id="O", operation_id="join", operation_instance_id="visit", unit_id="P", item_id="I",
                      demand_id="D", warehouse_id="W", supply_id="S", allocated_quantity=1, consume_s=1, consume_at="start")
    change = dict(parent_unit_id="P", operation_id="join", slot_id="left",
                  previous_bound_unit_ids=["old"], proposed_bound_unit_ids=["new"])
    actions = {WMS: dict(kind="warehouse_lot_reservation", item_id="I", allocations=[allocation]),
               MES: dict(kind="assembly_rebinding", **change)}
    plan = CandidatePlan("plan-a", "plant", (operation,), dict(site.revisions), "makespan", wall_clock_bound=False,
                         snapshot_id="cut-a", consistency="revision_checked", dispatch_executable=False,
                         pending_external_actions=tuple(actions[t] for t in reversed(kinds)),
                         material_lot_allocations=(allocation,) if WMS in kinds else (),
                         assembly_rebindings=(change,) if MES in kinds else ())
    return plan, certificate(plan)


def certificate(plan):
    return VerificationCertificate("cert-" + plan.plan_id, plan.plan_id, plan_digest(plan), "change-" + plan.plan_id,
                                   snapshot_id=plan.snapshot_id, consistency=plan.consistency)


def solved(plan, site):
    fresh = replace(plan, plan_id="plan-b", snapshot_id="cut-b", version_tokens=dict(site.revisions),
                    constraint_coverage_version="s1.1.confirmed.v1",
                    pending_external_actions=(), assembly_rebindings=(), dispatch_executable=True)
    return fresh, certificate(fresh)


def capture(site, plan):
    slot = dict(slot_id="left", bound_unit_ids=["old"], quantity=1, compatible_types=["door"],
                binding_policy="rebindable", actual_locked=False)
    visit = dict(parent_unit_id="P", operation_id="join", order_id="O", operation_instance_id="visit", visit_index=1,
                 route_version="r", segment_id="", slots=[slot])
    children = dict(old=dict(parent_unit_id="P", slot_key="assembly:visit/left", family="door", status="hold"),
                    new=dict(parent_unit_id=None, slot_key=None, family="door", status="normal"))
    supply = dict(supply_id="S", item_id="I", warehouse_id="W", stock_uom="ea", available_s=0,
                  on_hand=4, available=4, blocked=0, reserved=0, incoming_quantity=0)
    wire = dict(plant_namespace="plant", snapshot_id=plan.snapshot_id, protocol_version="1.1", consistency="revision_checked",
                revisions=dict(site.revisions), materials=dict(supplies=[supply]), assemblies=[visit])
    assembly = dict(plant_namespace="plant", revisions=dict(site.revisions), assemblies=[visit], children=children)
    inventory = {("O", "visit", "D", "S"): dict(lot_id="L", material_row_id="row", stock_uom="ea")}
    return wire, assembly, inventory


def ring():
    result = Mock()
    result.verify_and_consume_token.return_value = True
    result.acquire_leases.return_value = SimpleNamespace(holder_id="holder", epoch=3)
    return result


def capabilities():
    rows = [dict(target=t, read=True, write=True, compensate=True, readback=True, ready=True) for t in (WMS, MES)]
    health = dict(protocol_version="1.1", plant_namespace="plant", target_capabilities=rows)
    accepted = [ExecutionWitness("1.1", "plant", t, "plant", "write", "read", "recover") for t in (WMS, MES)]
    return CapabilityTable.from_health(health, "plant", "plant", accepted)
