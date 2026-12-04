"""The v1.1 read model is auditable before any new scheduling strategy is enabled."""

import json
from dataclasses import replace
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from iuos.adapters.southbound_fidelity import FidelityError, verify_input_fidelity
from iuos.adapters.southbound_graph import graph_from_cut
from iuos.domain import CandidatePlan, canonical_json
from iuos.engine.solver import CoverageError, plan_schedule
from iuos.engine.verifier import verify_plan
from tests.fakes.coverage_cases import JOB, FLOW, schedulable_view


def hybrid():
    path = Path(__file__).resolve().parents[2] / "southbound_kit/examples/v1_1/hybrid.json"
    return json.loads(path.read_text(encoding="utf-8"))


def read(view):
    return graph_from_cut(view, 78, 10)


class TopologyIR(TestCase):
    def test_distinct_read_source_is_bound_even_without_topology(self):
        for view in (schedulable_view(JOB), hybrid()):
            view.update(protocol_version="1.1", schema_version="1.1")
            main = read(view)
            view["source_id"] = "secondary"
            graph = read(view)
            self.assertEqual(graph.source_id, "secondary")
            self.assertNotEqual(main.source_constraints_digest, graph.source_constraints_digest)
            with self.assertRaises(FidelityError) as caught:
                verify_input_fidelity(view, replace(graph, source_id="elsewhere"))
            self.assertEqual(caught.exception.missing_constraints[0]["path"], ("source_id",))

    def test_unextended_v11_uses_the_original_ir_and_digest(self):
        for model in (JOB, FLOW):
            view = schedulable_view(model)
            view["plant"]["capacity_semantics"] = "concurrent_v2"
            legacy = read(view)
            self.assertNotIn('"topology"', canonical_json(legacy))
            view.update(protocol_version="1.1", schema_version="1.1")
            self.assertEqual(canonical_json(legacy), canonical_json(read(view)))

    def test_hybrid_cannot_be_downgraded_by_forcing_an_existing_strategy(self):
        graph = read(hybrid())
        self.assertEqual(graph.planning_model, "hybrid_plant")
        self.assertEqual(graph.constraint_coverage_version, "k3.v1")
        self.assertEqual(graph.source_constraints_digest, graph.normalized_constraints_digest)
        self.assertEqual(set(graph.unsupported_constraints), {
            "resource_slots", "production_batch", "hybrid_segment", "material_handoff", "hybrid_plant"})
        for strategy in (None, JOB, FLOW):
            with self.assertRaises(CoverageError) as caught:
                plan_schedule(replace(graph, unsupported_constraints={}), strategy=strategy)
            self.assertEqual(caught.exception.unsupported["hybrid_plant"], [graph.plant_namespace])
            candidate = CandidatePlan("bad", graph.plant_namespace, (), {}, "makespan", strategy_id=strategy or "")
            cert = verify_plan(candidate, graph)
            self.assertFalse(cert.verified)
            self.assertEqual(cert.violations[0]["invariant"], "constraint_coverage")
            self.assertEqual(cert.unsupported_constraints, graph.unsupported_constraints)

    def test_invalid_protocol_and_missing_topology_do_not_fall_through(self):
        view = schedulable_view(JOB)
        view["plant"]["planning_model"] = "hybrid_plant"
        for version in ("1.0", "1.1", "1.2"):
            view.update(protocol_version=version, schema_version=version)
            with self.subTest(version=version), self.assertRaises(ValueError):
                read(view)

    def test_each_topology_field_survives_conversion(self):
        view = hybrid()
        graph = read(view)
        for group, rows in view["topology"].items():
            for key, value in rows[0].items():
                with self.subTest(group=group, field=key):
                    changed = ("altered",) if isinstance(value, list) else value + (1 if type(value) is int else "-changed")
                    topology = graph.topology
                    items = getattr(topology, group)
                    bad = replace(items[0], **{key: changed})
                    altered = replace(topology, **{group: (bad, *items[1:])})
                    with patch("iuos.adapters.southbound_graph.read_topology", return_value=altered):
                        with self.assertRaises(FidelityError) as caught:
                            read(view)
                    expected = ("topology", group, 0, key) + ((0,) if isinstance(value, list) else ())
                    self.assertEqual(caught.exception.missing_constraints[0]["path"], expected)

    def test_invalid_identity_or_conservation_is_rejected(self):
        for group, field, value in (
                ("slots", "resource_id", "absent"), ("segments", "operation_instance_ids", ["unknown"]),
                ("batches", "member_instance_ids", ["unknown"]), ("handoffs", "input_quantity", 99),
                ("handoffs", "transfer_s", -1), ("handoffs", "quantity", True),
                ("handoffs", "buffer_id", "missing"), ("handoffs", "target_instance_id", "unknown")):
            view = hybrid()
            view["topology"][group][0][field] = value
            with self.subTest(group=group, field=field), self.assertRaises(ValueError):
                read(view)
        for group in hybrid()["topology"]:
            view = hybrid()
            rows = view["topology"][group]
            rows.append(rows[0])
            with self.subTest(duplicate=group), self.assertRaises(ValueError):
                read(view)

    def test_bindings_and_model_are_part_of_the_independent_digest(self):
        view = hybrid()
        graph = read(view)
        for table in ("schedules", "executions"):
            identity, record = next(iter(getattr(graph, table).items()))
            for field in ("slot_id", "batch_id", "segment_id"):
                with self.subTest(table=table, field=field):
                    broken = {identity: replace(record, **{field: ""})}
                    with patch(f"iuos.adapters.southbound_graph.{'allocations' if table == 'schedules' else table}",
                               return_value=broken), self.assertRaises(FidelityError) as caught:
                        read(view)
                    self.assertEqual(caught.exception.missing_constraints[0]["path"], ("locks", table, identity, field))
        unit, *others = graph.units
        position = dict(unit["current_position"])
        del position["slot_id"]
        broken = replace(graph, units=(dict(unit, current_position=position), *others))
        with self.assertRaises(FidelityError) as caught:
            verify_input_fidelity(view, broken)
        self.assertEqual(caught.exception.missing_constraints[0]["path"],
                         ("units", unit["unit_id"], "current_position", "slot_id"))
        with self.assertRaises(FidelityError) as caught:
            verify_input_fidelity(view, replace(graph, planning_model=JOB))
        self.assertEqual(caught.exception.missing_constraints[0]["path"], ("plant", "planning_model"))

    def test_no_invented_slot_or_implicit_segment_membership(self):
        for table in ("schedules", "executions"):
            for field in ("slot_id", "batch_id", "segment_id", "route_version", "operation_instance_id"):
                view = hybrid()
                view[table][0][field] = "unrelated"
                with self.subTest(table=table, field=field), self.assertRaises(ValueError):
                    read(view)
        for group in ("handoffs", "slots", "segments"):
            view = hybrid()
            view["topology"][group].pop()
            with self.subTest(group=group), self.assertRaises(ValueError):
                read(view)
        view = hybrid()
        view["topology"]["slots"][0]["mystery"] = "hidden"
        with self.assertRaises(ValueError):
            read(view)

    def test_unordered_start_ties_are_independent_of_completion_or_slot(self):
        from iuos.domain.topology import final_start_key, slot_start_key
        rows = [(5, "u2", "b"), (5, "u1", "c"), (5, "u1", "a"), (4, "u3", "d")]
        for feed in (rows, reversed(rows)):
            self.assertEqual([r[2] for r in sorted(feed, key=lambda r: final_start_key(*r))], list("dacb"))
        self.assertNotEqual(slot_start_key("machine", "s1", *rows[0]), slot_start_key("machine", "s2", *rows[0]))

    def test_parallel_slots_on_a_single_segment_do_not_enable_a_solver(self):
        view = schedulable_view(FLOW)
        view.update(protocol_version="1.1", schema_version="1.1")
        view["plant"]["capacity_semantics"] = "concurrent_v2"
        resource = view["resources"][0]
        resource.update(capacity=2, shift_quota=3)
        slots = [dict(resource_id=resource["resource_id"], slot_id=f"station-{n}") for n in range(2)]
        unit = view["units"][0]
        unit["operation_instances"] = [
            dict(operation_id=op, unit_id=unit["unit_id"], operation_instance_id=f"{op}/example",
                 route_version="r1", visit_index=1) for op in unit["route"]]
        segment = dict(segment_id="main", planning_model=FLOW, operation_instance_ids=[
            r["operation_instance_id"] for r in unit["operation_instances"]])
        view["topology"] = dict(slots=slots, segments=[segment], batches=[], handoffs=[])
        graph = read(view)
        self.assertEqual(graph.resources[resource["resource_id"]].capacity, 2)
        self.assertEqual(graph.resources[resource["resource_id"]].shift_quota, 3)
        self.assertEqual(graph.topology.slots[0].initial_setup, "")
        with self.assertRaises(CoverageError) as caught:
            plan_schedule(graph)
        self.assertEqual(caught.exception.unsupported, {"resource_slots": ["station-0", "station-1"],
                                                        "hybrid_segment": ["main"]})

    def test_missing_record_segment_is_rejected(self):
        for table in ("schedules", "executions"):
            view = hybrid()
            del view[table][0]["segment_id"]
            with self.subTest(table=table), self.assertRaises(ValueError):
                read(view)

    def test_readback_facts_are_immutable_and_each_field_is_audited(self):
        from southbound_kit.mock_receiver.validation import validate_wire
        view = with_facts()
        validate_wire("1.1", "snapshot", view)
        graph = read(view)
        self.assertEqual(graph.unsupported_constraints["inventory_reservation"], ("reserve-1",))
        self.assertEqual(graph.unsupported_constraints["buffer_event_identity"], ("event-1",))
        self.assertIn("assembly_binding", graph.unsupported_constraints)
        with self.assertRaises(TypeError):
            graph.inventory_reservations[0]["value"]["quantity"] = 2
        for group in ("inventory_reservations", "assembly_bindings", "buffer_events"):
            row = view[group][0]
            for path in ((k,) for k in row if k != "value"):
                self._missing_fact(view, graph, group, path)
            for key in row.get("value", {}):
                self._missing_fact(view, graph, group, ("value", key))

    def _missing_fact(self, view, graph, group, path):
        from copy import deepcopy
        with self.subTest(group=group, path=path):
            fact = deepcopy(view[group][0])
            target = fact if len(path) == 1 else fact["value"]
            del target[path[-1]]
            broken = replace(graph, **{group: (fact,)})
            with self.assertRaises(FidelityError) as failure:
                verify_input_fidelity(view, broken)
            self.assertEqual(failure.exception.missing_constraints[0]["path"], (group, 0, *path))

    def test_prerequisite_facts_cannot_be_ignored_on_legacy_models(self):
        view = schedulable_view(JOB)
        view.update(protocol_version="1.1", schema_version="1.1")
        view["inventory_reservations"] = with_facts()["inventory_reservations"]
        graph = read(view)
        with self.assertRaises(CoverageError) as refused:
            plan_schedule(graph)
        self.assertEqual(refused.exception.unsupported, {"inventory_reservation": ["reserve-1"]})


def with_facts():
    view = hybrid()
    unit = view["units"][0]
    visit = dict(unit["operation_instances"][-1], order_id=unit["order_id"])
    view["inventory_reservations"] = [dict(
        reservation_id="reserve-1", revision="rev-1", remaining_quantity=1,
        value=dict(**visit, demand_id="d-0", material_row_id="m1", material_id="ROOF",
                   warehouse_id="line-side", lot_id="lot-1", stock_uom="ea", quantity=2))]
    view["assembly_bindings"] = [dict(revision="rev-2", actual_locked=True,
        value=dict(**visit, slot_id="component-1", previous_child_unit_id="earlier",
                   new_child_unit_id="later", compatible_family="kit", binding_policy="soft", quantity=1))]
    view["buffer_events"] = [dict(**visit, segment_id="finish", event_id="event-1", buffer_id="PBS",
        occurred_at=view["captured_at"], plant_namespace=view["plant_namespace"], kind="buffer_exit",
        completed_quantity=1, source_id="native", stream_id="stream", sequence_no=1,
        protocol_version="1.1", schema_version="1.1")]
    return view
