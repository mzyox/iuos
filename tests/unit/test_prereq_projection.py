"""Real CP-SAT and Z3 on the independently read source after a durable prerequisite transaction."""

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import TestCase

from iuos.adapters.southbound_graph import graph_from_cut
from iuos.engine import ApprovalCoordinator, SagaWalStore, plan_schedule, verify_plan
from iuos.engine._prereq_actions import prepare_actions
from iuos.engine._prereq_projection import confirmed_graph
from iuos.engine._prerequisites import Prerequisites
from tests.fakes.coverage_cases import JOB
from tests.fakes.industrial import build_fake_bundle
from tests.fakes.prerequisite_site import MES, WMS, Site, capabilities, ring
from tests.helpers.substitute_cases import substitute_view
from tests.helpers.warehouse_cases import warehouse_view


def stock():
    wire = warehouse_view(JOB, [(1, ("W",))], [("S", "W", 1, 0, {})])
    wire["materials"]["requirements"][0]["requires_warehouse_lock"] = True
    wire["revisions"]["inventory:W/RESIN/L"] = "i"
    wire["units"][0].update(route_version="r", route=["visit"])
    wire["processes"]["operations"][0].update(route_version="r", unit_id="UNIT-1", operation_instance_id="visit")
    return wire, dict(inventory={("ORD-1", "visit", "need-1", "S"): dict(lot_id="L", material_row_id="row", stock_uom="ea")})


def marriage():
    wire = substitute_view(JOB)
    for unit in wire["units"]:
        unit.update(route_version="r")
    wire["revisions"].update({"order:ORDER-B": "o", "assembly:marriage/VIN/battery": "s", "unit:battery-01": "u"})
    visit = deepcopy(wire["assemblies"][0])
    visit.update(order_id="ORDER-B", operation_instance_id="marriage/VIN", visit_index=1, route_version="r", segment_id="")
    visit["slots"][0].update(binding_policy="rebindable", actual_locked=False)
    child = dict(family="battery", status="normal", slot_key=None, parent_unit_id=None)
    return wire, dict(assembly=dict(plant_namespace="plant", assemblies=[visit], revisions=dict(wire["revisions"]),
                                    children={"battery-01": child}))


class Projection(TestCase):
    def build(self, kind):
        wire, kwargs = stock() if kind == WMS else marriage()
        wire.update(protocol_version="1.1", schema_version="1.1", consistency="revision_checked", plant_namespace="plant")
        wire["plant"]["plant_namespace"] = "plant"
        for key in wire["revisions"]:
            if key.startswith(("schedule:", "execution:")):
                wire["revisions"][key] = "0"
        self.graph = graph_from_cut(wire, 78, 320)
        plan = plan_schedule(self.graph, approval_lead_seconds=0)
        cert = verify_plan(plan, self.graph)
        self.assertTrue(cert.verified, cert.violations)
        self.assertFalse(plan.dispatch_executable)
        self.site = Site()
        self.site.revisions = dict(wire["revisions"])
        wal = SagaWalStore(Path(self.enterContext(TemporaryDirectory())) / "wal.db")
        service = Prerequisites(lambda p, _: prepare_actions(p, wire, capabilities=capabilities(), **kwargs),
                                self.replan, self.site.ports(), capabilities=capabilities)
        self.c = ApprovalCoordinator(build_fake_bundle(), ring(), wal, "plant", sync_graph=lambda *_: self.graph,
                                     prerequisites=service)
        self.c.register_plan(plan)
        self.c.register_cert(cert)
        staged = self.c.stage_prerequisites(plan.plan_id, cert.cert_id, "confirm", 60,
                                            owner="owner", retain_until_unix=int(time()) + 600)
        completed = self.c.decide(staged.approval_id, True, "operator")
        self.assertEqual(completed.status.value, "committed", completed.decision_note)
        self.tx = wal.get_transaction(completed.tx_id)
        wire.update(snapshot_id="after", revisions=dict(self.site.revisions))
        event, = self.site.events.values()
        if kind == WMS:
            wire["inventory_reservations"] = [dict(revision="i+", reservation_id="sre-1", remaining_quantity=1,
                                                   value=event["value"])]
        else:
            wire["assembly_bindings"] = [dict(revision="s+", actual_locked=False, value=event["value"])]
            wire["assemblies"][0].update(kitting_ready=True)
            wire["assemblies"][0]["slots"][0].update(bound_unit_ids=["battery-01"])
            wire["units"][0]["parent_unit_id"] = "VIN"
        return wire

    def replan(self, _):
        plan = plan_schedule(self.graph, approval_lead_seconds=0)
        return plan, verify_plan(plan, self.graph)

    def test_exact_confirmations_clear_only_their_own_claims(self):
        for target in (WMS, MES):
            with self.subTest(target=target):
                wire = self.build(target)
                raw = graph_from_cut(wire, 78, 320)
                with self.assertRaises(ValueError):
                    plan_schedule(raw, approval_lead_seconds=0)
                self.graph = confirmed_graph(raw, self.tx)
                plan, cert = self.replan(None)
                self.assertTrue(plan.dispatch_executable)
                self.assertTrue(cert.verified, cert.violations)
                changed = replace(self.graph, prerequisite_tx_id="foreign")
                self.assertFalse(verify_plan(plan, changed).verified)
                with self.assertRaises(ValueError):
                    plan_schedule(changed, approval_lead_seconds=0)
                self.assertFalse(plan.pending_external_actions or plan.assembly_rebindings)
                linked = self.c.stage_linked_dispatch(self.tx.approval_id)
                self.assertEqual(linked.plan_id, plan.plan_id)
                self.assertFalse(self.c.adapters.schedule.records)
                result = self.c.decide(linked.approval_id, True, "operator")
                self.assertEqual(result.status.value, "committed", result.decision_note)
                self.assertTrue(self.c.adapters.schedule.records and self.c.adapters.execution.records)

    def test_partial_remaining_or_misowned_child_never_admitted(self):
        wire = self.build(WMS)
        wire["inventory_reservations"][0]["remaining_quantity"] = 0
        with self.assertRaises(ValueError):
            confirmed_graph(graph_from_cut(wire, 78, 320), self.tx)
        wire = self.build(MES)
        wire["units"][0]["parent_unit_id"] = None
        with self.assertRaises(ValueError):
            confirmed_graph(graph_from_cut(wire, 78, 320), self.tx)

    def test_after_image_cannot_relabel_or_duplicate_a_claimed_supply(self):
        wire = self.build(WMS)
        for duplicate in (True, False):
            copy = deepcopy(wire)
            supplies = copy["materials"]["supplies"]
            if duplicate:
                supplies.append(dict(supplies[0], supply_id="resold"))
            else:
                supplies[0]["source_doc"] = "replaced"
            graph = graph_from_cut(copy, 78, 320)
            with self.assertRaises(ValueError):
                confirmed_graph(graph, self.tx)
