"""Check slot-local outages independently at both wire and immutable IR boundaries."""

from dataclasses import replace
from unittest import TestCase

from iuos.adapters.southbound_fidelity import FidelityError, verify_input_fidelity
from iuos.adapters.southbound_graph import graph_from_cut
from iuos.domain.topology import ResourceSlot
from southbound_kit.mock_receiver.validation import ValidationError, validate_wire
from tests.fakes.slot_fixture import slot_cut
from tests.fakes.coverage_cases import stamp


class SlotOutageContract(TestCase):
    def test_local_interval_crosses_utc_offsets_and_is_immutable(self):
        view = slot_cut()
        start, end = "2026-12-03T08:00:00+08:00", "2026-12-03T00:00:30Z"
        windows = [[start, end]]
        view["topology"]["slots"][0]["unavailable_windows"] = windows
        validate_wire("1.1", "snapshot", view)
        graph = graph_from_cut(view, 78, 10)
        a, b = graph.topology.slots
        windows[0][0] = end
        self.assertEqual(a.unavailable_windows, ((start, end),))
        self.assertEqual(b.unavailable_windows, ())
        self.assertEqual(graph.resources[a.resource_id].unavailable_windows, ())
        self.assertEqual(graph.source_constraints_digest, graph.normalized_constraints_digest)

    def test_omission_and_empty_array_give_same_digest(self):
        view = slot_cut()
        baseline = graph_from_cut(view, 78, 10)
        view["topology"]["slots"][0]["unavailable_windows"] = []
        validate_wire("1.1", "snapshot", view)
        self.assertEqual(graph_from_cut(view, 78, 10).source_constraints_digest,
                         baseline.source_constraints_digest)

    def test_mutating_a_slot_endpoint_is_visible_to_independent_fidelity(self):
        view = slot_cut()
        slot = view["topology"]["slots"][1]
        slot["unavailable_windows"] = [[stamp(view, 1), stamp(view, 42)]]
        graph = graph_from_cut(view, 78, 10)
        a, b = graph.topology.slots
        changed = replace(b, unavailable_windows=((stamp(view, 1), stamp(view, 43)),))
        with self.assertRaises(FidelityError) as exc:
            verify_input_fidelity(view, replace(graph, topology=replace(graph.topology, slots=(a, changed))))
        self.assertEqual(exc.exception.missing_constraints[0]["path"],
                         ("topology", "slots", 1, "unavailable_windows", 0, 1))
        self.assertNotEqual(graph.source_constraints_digest, graph_from_cut(slot_cut(), 78, 10).source_constraints_digest)

    def test_invalid_windows_fail_in_wire_and_ir(self):
        start = "2026-12-03T08:00:00+08:00"
        end = "2026-12-03T08:00:01+08:00"
        for windows in (None, "", [None], [[start]], [[start, end, end]], [[start, start]],
                        [[end, start]], [[start, "2026-12-03T09:00:00+10:00"]],
                        [["2026-12-03T08:00:00", end]], [["2026-12-03T08:00:00.000+08:00", end]],
                        [["2026-12-03T08:00:00+08:60", end]], [["2026-11-31T08:00:00Z", end]],
                        [[True, end]], [[start, None]]):
            view = slot_cut()
            view["topology"]["slots"][0]["unavailable_windows"] = windows
            with self.subTest(windows=windows):
                with self.assertRaisesRegex(ValidationError, r"slots\[0\]\.unavailable_windows"):
                    validate_wire("1.1", "snapshot", view)
                with self.assertRaises(ValueError):
                    ResourceSlot("machine-form", "A", unavailable_windows=windows)
