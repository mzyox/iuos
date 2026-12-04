"""Admission and source preservation for two-segment timed production."""
from dataclasses import replace
from unittest import TestCase

from tests.fakes.hybrid_fixture import hybrid_cut, hybrid_graph
from iuos.adapters.southbound_fidelity import verify_input_fidelity
from iuos.domain.fidelity import FidelityError
from iuos.domain.strategy_coverage import coverage_for
from iuos.engine._strategy import select_strategy, CoverageError


class HybridContract(TestCase):
    def test_mixed_route_and_explicit_scoped_coverage(self):
        g = hybrid_graph(hybrid_cut(groups=2))
        self.assertEqual(g.constraint_coverage_version, "k3.hybrid.v1")
        self.assertFalse(g.unsupported_constraints)
        strategy, names = select_strategy(g)
        self.assertEqual(strategy.strategy_id, "hybrid_plant")
        rows = coverage_for(g.constraint_coverage_version, strategy.strategy_id)
        for name in ("material_handoff", "hybrid_segment", "production_batch", "resource_slots", "hybrid_plant"):
            self.assertIn(name, names)
            self.assertEqual(rows[name].maturity, "L4")
        for wrong in ("flow_sequence", "discrete_job_shop"):
            with self.assertRaises(CoverageError):
                select_strategy(g, wrong)

    def test_unnamed_capacity_or_foreign_commodity_cannot_be_consumed(self):
        for bad in ("quantity", "material_id", "stock_uom", "crossed"):
            w = hybrid_cut()
            first, second = w["topology"]["handoffs"]
            if bad == "quantity":
                first.update(quantity=2, input_quantity=2, output_quantity=2)
            elif bad == "crossed":
                first["target_instance_id"], second["target_instance_id"] = second["target_instance_id"], first["target_instance_id"]
            else:
                first[bad] = "kg"
            with self.subTest(field=bad), self.assertRaises(ValueError):
                select_strategy(hybrid_graph(w))

    def test_all_segment_edge_fields_bound_to_the_cut(self):
        w = hybrid_cut()
        g = hybrid_graph(w)
        a, b = g.topology.handoffs
        for field, value in w["topology"]["handoffs"][0].items():
            change = value + 1 if type(value) is int else value + "-wrong"
            bad = replace(g.topology, handoffs=(replace(a, **{field: change}), b))
            with self.subTest(field=field), self.assertRaises(FidelityError):
                verify_input_fidelity(w, replace(g, topology=bad), max_spindle_temp_c=78)
        with self.assertRaises(FidelityError):
            verify_input_fidelity(w, replace(g, batch_as_of=""), max_spindle_temp_c=78)
