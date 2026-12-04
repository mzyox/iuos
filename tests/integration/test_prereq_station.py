"""Workstation contract with simulated industrial adapters and a real Ring-0 journal."""

from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.fakes.prerequisite_site import Site, MES, WMS
from tests.integration.prereq_station import Workstation, apply_binding, exercise, join_cut, native_catalog


def capture(site, kinds):
    wire = join_cut(assembly=MES in kinds, warehouse=WMS in kinds)
    wire["revisions"].update(site.revisions)
    options = {}
    if MES in kinds:
        slots, children = native_catalog()
        bound = ("commit", MES) in site.log and ("compensate", MES) not in site.log
        slots = [dict(slot_id=s["slot_id"], quantity=1, compatible_types=[s["compatible_family"]],
                      bound_unit_ids=[c["unit_id"]] if bound or i else [],
                      actual_locked=False, binding_policy="locked" if i else "rebindable")
                 for i, (s, c) in enumerate(zip(slots, children))]
        members = {r["unit_id"]: dict(r, parent_unit_id="P" if bound or i else None,
                                      slot_key=("assembly:marriage/P/" + r["family"]) if bound or i else None)
                   for i, r in enumerate(children)}
        item = dict(parent_unit_id="P", order_id="O", operation_id="marriage", operation_instance_id="marriage/P",
                    route_version="r", visit_index=1, segment_id="", kitting_ready=bound, slots=slots)
        facts = [dict(value=e["value"], revision=e["after_revisions"]["assembly:marriage/P/battery"], actual_locked=False)
                 for e in site.events.values() if e["target"] == MES and e["action"] == "commit" and bound]
        state = dict(assemblies=[item], revisions=dict(site.revisions), children=members, assembly_bindings=facts,
                     plant_namespace="plant")
        options["assembly"] = state
        apply_binding(wire, state)
    if WMS in kinds:
        options["inventory"] = {("O", "marriage/P", "need-1", "S"): dict(lot_id="L", material_row_id="row", stock_uom="ea")}
        wire["inventory_reservations"] = [dict(value=e["value"], revision=e["after_revisions"]["inventory:W/RESIN/L"],
                                               reservation_id=e["reservation_id"], remaining_quantity=e["value"]["quantity"])
                                            for e in site.events.values() if e["target"] == WMS and e["action"] == "commit"]
    wire["snapshot_id"] = "current" if site.events else "original"
    return wire, options


def receiver(kinds):
    site = Site()
    site.revisions = {"inventory:W/RESIN/L": "i", "order:O": "o", "assembly:marriage/P/battery": "s",
                      "unit:battery-01": "u", "unit:chassis-01": "c"}
    return site, Workstation(lambda: capture(site, kinds), site.ports())


class StationDecisions(TestCase):
    def test_between_capture_drift_blocks_before_creating_a_ticket(self):
        site, fixture = receiver((WMS, MES))
        first = fixture.capture()
        site.revisions["unit:battery-01"] = "other-owner"
        samples = iter((first, fixture.capture()))
        fixture.source.capture = lambda: next(samples)
        with self.assertRaisesRegex(ValueError, "changed"):
            fixture.source.read()
        self.assertEqual(site.log, [])

    def test_both_single_and_joint_with_restart(self):
        for kinds in ((MES,), (WMS,), (WMS, MES)):
            with self.subTest(kinds=kinds):
                site, fixture = receiver(kinds)
                exercise(self, fixture, restart=True)
                self.assertEqual(site.log, [("commit", kind) for kind in kinds])

    def test_lost_acknowledgement_needs_a_separate_operator_recovery_decision(self):
        site, fixture = receiver((WMS, MES))
        site.lost.add(("commit", MES))
        fixture.ports[MES].lookup = lambda _: None
        with TemporaryDirectory() as folder:
            with fixture.open(folder) as station:
                failed = station.decide(fixture.stage()["approval_id"], True, "operator")
                self.assertEqual(failed["status"], "recovery_required")
            with fixture.open(folder) as station:
                with self.assertRaises(RuntimeError):
                    station.stage("recover", tx_id=failed["tx_id"])
                fixture.ports[MES].lookup = site.events.get
                recovery = station.stage("recover", tx_id=failed["tx_id"])
                self.assertEqual(len(site.log), 2)
                result = station.decide(recovery["approval_id"], True, "operator")
                self.assertEqual(result["status"], "rolled_back")
                self.assertEqual(site.log[2:], [("compensate", MES), ("compensate", WMS)])
                self.assertNotIn("site-private", str(result))
                self.assertFalse(fixture.adapters.schedule.records)

    def test_discrete_program_request_survives_station_restart_and_needs_new_decision(self):
        from time import time
        from iuos.adapters.southbound_graph import graph_from_cut
        from tests.fakes.industrial import build_fake_bundle
        from tests.unit.test_prereq_projection import stock

        wire, mapping = stock()
        wire.update(protocol_version="1.1", schema_version="1.1", consistency="revision_checked", plant_namespace="plant")
        wire["plant"]["plant_namespace"] = "plant"
        wire["control"][0]["project_resources"] = ["machine-finish"]
        wire["revisions"].update({"schedule:ORD-1": "0", "execution:ORD-1": "0"})
        site = Site()
        site.revisions = dict(wire["revisions"])

        def primary():
            if site.events:
                event, = site.events.values()
                wire.update(snapshot_id="confirmed", revisions=dict(site.revisions), inventory_reservations=[
                    dict(revision=event["after_revisions"]["inventory:W/RESIN/L"], reservation_id=event["reservation_id"],
                         remaining_quantity=1, value=event["value"])])
            return wire, mapping

        fixture = Workstation(primary, site.ports())
        fixture.adapters = build_fake_bundle(control=graph_from_cut(wire, 78, 300).control.values())
        with TemporaryDirectory() as folder:
            with fixture.open(folder) as station:
                plan, cert = fixture.replan(None, include_plc_codegen=True)
                fixture.runtime.coordinator.register_plan(plan)
                fixture.runtime.coordinator.register_cert(cert)
                a = station.stage("prepare", plan_id=plan.plan_id, cert_id=cert.cert_id, owner="supervisor",
                                  retain_until_unix=int(time()) + 1800)
                result = station.decide(a["approval_id"], True, "operator")
                self.assertEqual(result["status"], "committed")
                self.assertEqual(site.log, [("commit", WMS)])
                self.assertFalse(fixture.adapters.control.programs or fixture.adapters.schedule.records)
            with fixture.open(folder) as station:
                b = station.stage("dispatch", approval_id=a["approval_id"])
                self.assertNotEqual(b["cert_id"], cert.cert_id)
                self.assertEqual(b["snapshot_id"], "confirmed")
                self.assertFalse(fixture.adapters.control.programs or fixture.adapters.execution.records)
                result = station.decide(b["approval_id"], True, "operator")
                self.assertEqual(result["status"], "committed", result["decision_note"])
                self.assertEqual([step["adapter"] for step in result["receipts"]], ["schedule", "execution", "control"])
                self.assertTrue(fixture.adapters.control.programs["machine-finish"])
                self.assertTrue(fixture.runtime.ring0.verify_audit_chain())
