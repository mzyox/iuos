"""Verify a mixed discrete order's physical single-unit assignments survive the native APS wire."""

from dataclasses import replace
from unittest import TestCase

from iuos.domain import ScheduleAllocation
from iuos.adapters.http_client import OptimisticLockError
from tests.fakes.frepple import make_frepple
from tests.fakes.native_transport import APS


class NativeUnitQuantityTests(TestCase):
    def test_split_units_each_write_and_read_one_piece_for_a_two_piece_demand(self):
        native = {}
        port, _ = make_frepple(native)
        port.transport.routes["GET", APS + "demand/ORD-A/"] = {"quantity": "2"}
        first = ScheduleAllocation("part-one", "ORD-A", "inspect", ("R",), "2026-12-03T08:00:00+00:00",
                                   "2026-12-03T08:02:00+00:00", 0, 2, unit_id="replacement-1", quantity=1)
        second = replace(first, unit_id="replacement-2", allocation_id="part-two")
        port.write_allocations([first, second], port.read_versions(["ORD-A"]))
        self.assertEqual(sorted(int(r["quantity"]) for r in native.values()), [1, 1])
        self.assertCountEqual(port.read_allocations(["ORD-A"]), [first, second])
        # Repeat staging/dispatch after refreshing the snapshot. The same instances retain quantity and native IDs.
        before = set(native)
        port.write_allocations([first, second], port.read_versions(["ORD-A"]))
        self.assertEqual(set(native), before)
        legacy = replace(first, allocation_id="legacy", quantity=None, operation_instance_id="legacy-pass")
        port.write_allocations([legacy], port.read_versions(["ORD-A"]))
        self.assertEqual([int(r["quantity"]) for r in native.values()], [2])
        self.assertEqual(port.read_allocations(["ORD-A"]), (legacy,))
        explicit = replace(legacy, quantity=1)
        receipt = port.write_allocations([explicit], port.read_versions(["ORD-A"]))
        self.assertEqual(len(native), 1)
        self.assertEqual(port.read_allocations(["ORD-A"]), (explicit,))
        port.compensate(receipt)
        self.assertEqual(port.read_allocations(["ORD-A"]), (legacy,))
        next(iter(native.values()))["status"] = "confirmed"
        with self.assertRaises(OptimisticLockError):
            port.prepare_write([explicit], port.read_versions(["ORD-A"]))
        self.assertEqual(port.read_allocations(["ORD-A"]), (legacy,))
