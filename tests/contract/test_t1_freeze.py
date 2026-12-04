"""Frozen v1.1 counterexamples and all seven isolated automotive scenarios."""

from copy import deepcopy
import unittest

from southbound_kit.mock_receiver.runner import run_conformance
from southbound_kit.mock_receiver.server import running_receiver
from southbound_kit.mock_receiver.topology import validate_topology
from southbound_kit.mock_receiver.validation import ValidationError, validate
from tests.fakes.automotive_emitter import AutomotiveEmitter, CASES
from tests.fakes.southbound import adapter, example


class FrozenContract(unittest.TestCase):
    def test_multiwarehouse_claims_are_consumed_once(self):
        s = example("assembly")
        bal = s["materials"]["supplies"][0]
        r = s["materials"]["requirements"][0]
        source, wip = bal["warehouse_id"], "WIP"
        alt = dict(bal, supply_id="alt", warehouse_id="source2",on_hand=9,blocked=3,reserved=4,available=2)
        work = dict(bal, supply_id="issued", warehouse_id=wip, warehouse_kind="wip",on_hand=2,
                    issued_unconsumed=2,available=0)
        quarantine = dict(bal, supply_id="blocked",warehouse_id="quarantine",warehouse_kind="quarantine",available=0)
        s["materials"]["supplies"].extend((alt,work,quarantine))
        r.update(gross_quantity=5, satisfied_quantity=3, quantity=2, consumed_quantity=1,
                 allowed_warehouse_ids=[source],wip_claims=[dict(supply_id="issued",quantity=2)])
        other = dict(r, demand_id="other", allowed_warehouse_ids=["source2"], gross_quantity=2,
                     satisfied_quantity=0,quantity=2,consumed_quantity=0,wip_claims=[])
        s["materials"]["requirements"].append(other)
        validate("snapshot",s)
        validate_topology(s)
        for row, changes in ((other,dict(wip_claims=r["wip_claims"],satisfied_quantity=2,quantity=0)),
                             (alt,dict(available=6)),(quarantine,dict(available=1)),
                             (r,dict(allowed_warehouse_ids=[wip])),(r,dict(quantity=1))):
            with self.subTest(changes=changes):
                saved = deepcopy(row)
                row.update(changes)
                with self.assertRaises(ValidationError):
                    validate_topology(s)
                row.clear()
                row.update(saved)

    def test_slot_status_and_alias_invariants(self):
        for target, update in ((("units",1),dict(status="repair")),
                               (("units",1),dict(parent_unit_id="missing")),
                               (("assemblies",0),dict(kitting_ready=False))):
            view = example("assembly")
            view[target[0]][target[1]].update(update)
            with self.assertRaises(ValidationError):
                validate_topology(view)
        msg = example("push")["telemetry"]
        validate("telemetry", dict(msg,vendor_extension=2,vendor_clock_at="unrelated vendor format"))
        view = example("automotive")
        view["event_watermarks"]["sensor_at"] = 5
        validate("snapshot",view)
        with self.assertRaises(ValidationError):
            validate("telemetry",dict(msg,vendor_extension=2),strict_unknown_fields=True)

    def test_repeatable_clock_and_independent_large_run(self):
        for scenario in CASES:
            first = AutomotiveEmitter(seed=17,scenario=scenario)
            second = AutomotiveEmitter(seed=17,scenario=scenario)
            self.assertEqual(first.transmission(),second.transmission())
            self.assertEqual(first.advance(10),second.advance(10))
            self.assertEqual(first.state,second.state)
            self.assertNotEqual(first.advance(),AutomotiveEmitter(seed=18,scenario=scenario).advance())
        first = AutomotiveEmitter(seed=17)
        first.advance(240)
        self.assertGreater(first.state["event_watermarks"]["mes"], 4)
        self.assertTrue(any(u["position_revision"] for u in first.state["units"]))
        validate_topology(first.state)
        large = AutomotiveEmitter(seed=7, units=1000)
        self.assertEqual(len(large.state["assemblies"]),1000)
        validate_topology(large.state)

    def test_all_seven_scenarios_pass_the_http_gates(self):
        for case in CASES:
            with self.subTest(case=case), adapter(legacy=False,scenario=case,seed=7) as peer, running_receiver() as http:
                http.witness = peer.witness
                report = run_conformance(peer.url,http)
                self.assertTrue(report["conformance_passed"], report["gates"])
                self.assertEqual([g["status"] for g in report["gates"]], ["PASS"]*6)
                for dom in ("aps_schedule","mes_execution"):
                    self.assertEqual(set(report["capability_matrix"][dom].values()),{"PASS"})
                self.assertEqual(peer.original,peer.state)

