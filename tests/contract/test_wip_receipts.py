"""Only unencumbered physical WIP can back a claim at the snapshot cut."""

from unittest import TestCase

from southbound_kit.mock_receiver.topology import validate_topology
from southbound_kit.mock_receiver.validation import ValidationError, validate
from tests.fakes.southbound import example
from twin_hub.simulation.materials import Materials


class WorkInProgressReceipts(TestCase):
    def setUp(self):
        self.view = example("automotive")
        self.lot, = self.view["materials"]["supplies"]
        self.lot.update(warehouse_id="work", warehouse_kind="wip", available=0, issued_unconsumed=1)
        self.need, = self.view["materials"]["requirements"]
        self.need.update(quantity=0, satisfied_quantity=1,
                         wip_claims=[dict(supply_id=self.lot["supply_id"], quantity=1)])

    def test_unreceived_wip_cannot_satisfy_a_claim(self):
        validate("snapshot", self.view)
        with self.assertRaises(ValidationError) as caught:
            validate_topology(self.view)
        self.assertEqual(caught.exception.path, "$.materials.supplies[0].issued_unconsumed")

    def test_simulator_cannot_turn_a_purchase_into_issued_wip(self):
        ledger = Materials(self.view, {})
        self.assertEqual(ledger.balances[self.lot["supply_id"]], 0)

    def test_receipt_must_leave_enough_physical_stock_after_reservations_and_holds(self):
        self.lot.update(issued_unconsumed=0)
        self.need.update(quantity=1, satisfied_quantity=0, wip_claims=[])
        validate_topology(self.view)
        self.lot.update(incoming_quantity=0, on_hand=3, reserved=1, blocked=1, issued_unconsumed=1,
                        available_at=self.view["as_of"], available_s=0)
        self.need.update(quantity=0, satisfied_quantity=1,
                         wip_claims=[dict(supply_id=self.lot["supply_id"], quantity=1)])
        validate("snapshot", self.view)
        validate_topology(self.view)
        self.assertEqual(Materials(self.view, {}).balances[self.lot["supply_id"]], 1)
        self.lot.update(blocked=2)
        with self.assertRaises(ValidationError):
            validate_topology(self.view)
        self.assertEqual(Materials(self.view, {}).balances[self.lot["supply_id"]], 0)
