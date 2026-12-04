"""Physical invariants of the private per-track queues, kit and issue ledgers."""

from copy import deepcopy
from unittest import TestCase

from tests.fakes.automotive_emitter.model import example
from twin_hub.simulation.assemblies import Assemblies
from twin_hub.simulation.buffers import Buffers
from twin_hub.simulation.materials import Materials


class BufferTests(TestCase):
    def buffer(self, kind, capacities, window=0):
        snapshot = example("assembly")
        row = snapshot["buffers"][0]
        row.update(kind=kind, capacity=sum(capacities), min_lag_s=0,
                   lanes=[dict(lane_id=str(i), capacity=c, units=[]) for i, c in enumerate(capacities)],
                   resequence_policy=dict(allow_resequence=bool(window), max_swap_window=window))
        return Buffers(snapshot), row["buffer_id"]

    def test_multi_lane_preserves_lane_order_and_bounds_global_displacement(self):
        buffers, area = self.buffer("multi_lane", [2, 2], 1)
        for i, uid in enumerate(("first", "second", "third", "fourth")):
            buffers.enter(area, uid, i)
        self.assertFalse(buffers.can_enter(area))
        self.assertEqual(buffers.wait("second", ["J1"], 4), (None, None))
        buffers.pull("second", 4)
        self.assertEqual(buffers.wait("fourth", ["J1"], 4)[0], "upstream_wait")
        self.assertEqual(buffers.wait("third", ["J1"], 4)[0], "upstream_wait")
        buffers.pull("first", 5)
        self.assertEqual(buffers.wait("fourth", ["J1"], 5), (None, None))
        self.assertEqual(buffers.target(["B1"], ["J1"]), area)
        self.assertIsNone(buffers.target(["B1"], ["C1"]))

    def test_soak_and_random_access_preserve_independent_slots_and_snapshot(self):
        for kind in ("random_access", "soak_rack"):
            snapshot = example("assembly")
            snapshot["buffers"][0]["kind"] = kind
            snapshot["buffers"][0]["min_lag_s"] = 120
            original = deepcopy(snapshot)
            storage = Buffers(snapshot)
            area = snapshot["buffers"][0]["buffer_id"]
            storage.enter(area, "one", 0)
            storage.enter(area, "two", 1)
            self.assertEqual(storage.wait("two", ["J1"], 119), ("soak_wait", 121))
            self.assertEqual(storage.wait("two", ["J1"], 121), (None, None))
            storage.pull("one", 121)
            storage.enter(area, "three", 123)
            self.assertEqual(storage.events[-1]["position_index"], 0)
            self.assertEqual(original, snapshot)

    def test_opening_fifo_with_past_entry_releases_exactly_when_lag_expires(self):
        cut = example("automotive")
        cut["as_of"] = "2026-12-03T08:01:00+08:00"
        buffers = Buffers(cut)
        self.assertEqual(buffers.wait("VIN-01", ["P1"], 10), ("soak_wait", 30))
        self.assertEqual(buffers.wait("VIN-01", ["P1"], 30), (None, None))
        self.assertEqual(buffers.wait("VIN-01", ["A1"], 30)[0], "upstream_wait")
        fifo, area = self.buffer("fifo_lane", [2])
        fifo.enter(area, "one", 0)
        fifo.enter(area, "two", 1)
        self.assertEqual(fifo.wait("two", ["J1"], 1)[0], "upstream_wait")
        fifo.pull("one", 2)
        self.assertEqual(fifo.wait("two", ["J1"], 2), (None, None))

    def test_atomic_kit_pulls_multiple_fifo_tokens_from_the_head_only(self):
        fifo, area = self.buffer("fifo_lane", [3])
        for i, uid in enumerate(("child-a", "child-b", "parent")):
            fifo.enter(area, uid, i)
        self.assertEqual(fifo.withdrawal(["parent", "child-b"], ["J1"], 5)[1], "upstream_wait")
        ordered, reason, wake, blocked = fifo.withdrawal(["parent", "child-b", "child-a"], ["J1"], 5)
        self.assertEqual((reason, wake, blocked), (None, None, None))
        self.assertEqual(ordered, ["child-a", "child-b", "parent"])
        self.assertFalse(fifo.can_enter(area))
        for uid in ordered:
            fifo.pull(uid, 5)
        self.assertTrue(fifo.can_enter(area))


class MaterialTests(TestCase):
    def setUp(self):
        self.cut = example("assembly")
        self.demand = self.cut["materials"]["requirements"][0]
        self.lots = self.cut["materials"]["supplies"]
        self.unit = self.cut["units"][0]

    def test_bound_wip_is_consumed_once_and_net_quantities_are_not_debited_twice(self):
        self.lots[0].update(warehouse_id="in-process", warehouse_kind="wip", available=0, issued_unconsumed=1)
        self.demand.update(quantity=0, satisfied_quantity=1,
                           wip_claims=[dict(supply_id=self.lots[0]["supply_id"], quantity=1)])
        other = dict(self.demand, order_id="other", demand_id="other-demand")
        self.cut["materials"]["requirements"].append(other)
        ledger = Materials(self.cut, {})
        ledger.consume(self.unit, "potting", 0)
        self.assertEqual(ledger.check(self.unit, "potting", 0), [])
        missing = ledger.check(dict(self.unit, order_id="other"), "potting", 0)
        self.assertEqual(missing[0]["shortage_quantity"], 1)

    def test_warehouse_quarantine_blocked_scoped_and_atomic_issue(self):
        stock = self.lots[0]
        self.lots.extend([dict(stock, supply_id="other", warehouse_id="other-source", on_hand=99, available=99),
                          dict(stock, supply_id="qa", warehouse_id="quarantine", warehouse_kind="quarantine"),
                          dict(stock, supply_id="earmarked", order_id="other")])
        stock.update(on_hand=5, reserved=1, blocked=3, available=1)
        self.demand.update(quantity=2, gross_quantity=2)
        ledger = Materials(self.cut, {})
        self.assertEqual(ledger.check(self.unit, "potting", 0)[0]["shortage_quantity"], 1)
        with self.assertRaises(ValueError):
            ledger.consume(self.unit, "potting", 0)
        self.assertEqual(ledger.check(self.unit, "potting", 1)[0]["shortage_quantity"], 1)

    def test_material_delay_applies_to_exact_clock_from_as_of(self):
        self.cut["as_of"] = "2026-12-03T08:00:30+08:00"
        self.lots[0]["available_at"] = "2026-12-03T08:01:00+08:00"
        assumptions = dict(material_delays=[dict(item_id="RESIN", delay_s=300)])
        ledger = Materials(self.cut, assumptions)
        self.assertEqual(ledger.arrivals, (330,))
        self.assertEqual(ledger.check(self.unit, "potting", 329)[0]["shortage_quantity"], 1)
        self.assertEqual(ledger.check(self.unit, "potting", 330), [])
        ledger.consume(self.unit, "potting", 330)
        self.assertEqual(self.lots[0]["available"], 1)

    def test_flexible_source_assignment_can_reserve_narrow_warehouse(self):
        self.lots.append(dict(self.lots[0], supply_id="second", warehouse_id="wh2"))
        narrow = dict(self.demand, demand_id="narrow")
        self.demand["allowed_warehouse_ids"] = ["line-side", "wh2"]
        self.cut["materials"]["requirements"].append(narrow)
        ledger = Materials(self.cut, {})
        self.assertEqual(ledger.check(self.unit, "potting", 0), [])
        ledger.consume(self.unit, "potting", 0)

    def test_repeated_lines_on_one_wip_lot_preserve_each_claim_quantity(self):
        lot = self.lots[0]
        lot.update(warehouse_id="in-process", warehouse_kind="wip", available=0,
                   on_hand=3, issued_unconsumed=3)
        claim = dict(supply_id=lot["supply_id"], quantity=1)
        self.demand.update(quantity=0, gross_quantity=3, satisfied_quantity=3,
                           wip_claims=[claim, dict(claim, quantity=2)])
        ledger = Materials(self.cut, {})
        ledger.consume(self.unit, "potting", 0)
        self.assertEqual(ledger.balances[lot["supply_id"]], 0)

    def test_option_demand_issues_once_per_eligible_unit(self):
        cut = example("automotive")
        ledger = Materials(cut, {})
        first, second = cut["units"]
        ledger.consume(first, "assembly", 600)
        self.assertEqual(ledger.check(second, "assembly", 600), [])
        second["options"] = first["options"]
        self.assertEqual(ledger.check(second, "assembly", 600)[0]["shortage_quantity"], 1)


class AssemblyTests(TestCase):
    def test_proven_arrival_allows_substitute_but_incompatible_or_missing_is_held(self):
        cut = example("assembly")
        kit = cut["assemblies"][0]
        kit["slots"][0]["compatible_types"].append("substitute")
        cut["units"][1]["attributes"]["item_id"] = "substitute"
        kit["kitting_ready"] = False
        kits = Assemblies(cut)
        arrived = {"chassis-01"}
        missing = kits.missing("PACK-01", "join", arrived)
        self.assertEqual([r["slot_id"] for r in missing], ["potting"])
        arrived.add("potting-01")
        self.assertEqual(kits.missing("PACK-01", "join", arrived), [])
        self.assertEqual(kits.parent_operation("potting-01"), ("PACK-01", "join"))
        cut["units"][1]["attributes"]["item_id"] = "different"
        self.assertTrue(Assemblies(cut).missing("PACK-01", "join", arrived))
        kit["slots"][1]["bound_unit_ids"] = []
        self.assertEqual(len(Assemblies(cut).missing("PACK-01", "join", arrived)), 2)
