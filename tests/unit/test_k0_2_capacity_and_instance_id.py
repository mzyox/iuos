"""Frozen K0.2 acceptance from raw capacity/route declarations through independent read-back."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from unittest import TestCase

from iuos.adapters.erpnext_dispatch import ERPNextDispatchAdapter
from iuos.adapters.southbound_fidelity import FidelityError, verify_input_fidelity
from iuos.adapters.southbound_records import outgoing
from iuos.domain import ExecutionRecord, sha256_hex
from iuos.domain.instances import same_instance
from iuos.engine import CoverageError, plan_schedule, verify_plan
from iuos.engine.saga import _change_records
from southbound_bridge.template import make_template
from southbound_kit.mock_receiver.topology import validate_topology
from southbound_kit.mock_receiver.validation import validate
from tests.fakes.k0_snapshots import schedulable_view, translate
from tests.fakes.k0_2_snapshots import repeated_inspection, twice_through_flow
from tests.unit.test_erpnext_dispatch import DispatchHttp, PLANT
from twin_hub.simulation import RunStore
from twin_hub.projection.mirror import Mirror, snapshot_state


def checked(view, **options):
    validate("snapshot", view)
    validate_topology(view)
    graph = translate(view)
    plan = plan_schedule(graph, approval_lead_seconds=0, **options)
    assert plan.feasible, (plan.status, plan.rejected_candidates, plan.infeasibility_explanation)
    return graph, plan


def identities(rows):
    return [(r.operation_id, r.operation_instance_id, r.unit_id, r.visit_index, r.route_version) for r in rows]


class CapacityContract(TestCase):
    def test_legacy_48_units_means_one_slot_and_quota_48(self):
        old = twice_through_flow()
        del old["plant"]["capacity_semantics"]
        for row in old["resources"]:
            del row["shift_quota"]
            row["capacity"] = 48
        graph, plan = checked(old)
        self.assertTrue(verify_plan(plan, graph).verified)
        self.assertEqual(tuple(graph.legacy_migrations), ("flow_resource_capacity_to_shift_quota",))
        self.assertEqual({(r.capacity, r.shift_quota) for r in graph.resources.values()}, {(1, 48)})
        self.assertEqual({(r.capacity, r.shift_quota) for r in graph.planning.flow.lines.values()}, {(1, 48)})
        self.assertEqual(graph.source_constraints_digest, graph.normalized_constraints_digest)
        self.assertEqual(graph.planning.flow.inter_stage_buffers["queue"].buffer_capacity, 1)
        rid, res = next(iter(graph.resources.items()))
        with self.assertRaises(FidelityError):
            verify_input_fidelity(old, replace(graph, resources={**graph.resources, rid: replace(res, shift_quota=47)}))

    def test_explicit_slots_above_one_are_refused_even_with_explicit_null_quota(self):
        for marker, quota in (("concurrent_v2", 48), ("concurrent_v2", None), ("legacy_v1_flow_quota", None)):
            with self.subTest(marker=marker, quota=quota):
                view = twice_through_flow()
                view["plant"]["capacity_semantics"] = marker
                invalid = view["resources"][0]["resource_id"]
                view["resources"][0].update(capacity=2, shift_quota=quota)
                graph = translate(view)
                with self.assertRaises(CoverageError) as rejected:
                    plan_schedule(graph)
                self.assertEqual(rejected.exception.strategy_id, "flow_sequence")
                self.assertEqual(rejected.exception.unsupported["multi_capacity_resource"], [invalid])
                self.assertFalse(graph.legacy_migrations)

    def test_quota_is_cumulative_and_a_null_quota_allows_multiple_sequential_units(self):
        source = twice_through_flow()
        graph, plan = checked(source)
        self.assertTrue(verify_plan(plan, graph).verified)
        source["resources"][0]["shift_quota"] = 1
        limited = translate(source)
        self.assertEqual(plan_schedule(limited).status, "INFEASIBLE")
        forged = replace(plan, source_constraints_digest=limited.source_constraints_digest,
                         normalized_constraints_digest=limited.normalized_constraints_digest)
        self.assertFalse(verify_plan(forged, limited).verified)


class PhysicalCapacityContract(TestCase):
    def test_discrete_template_and_solver_allow_spare_slot_but_charge_retained_booking_to_quota(self):
        view = schedulable_view("discrete_job_shop")
        resource = view["resources"][0]
        resource.update(capacity=2, shift_quota=2)
        origin = datetime.fromisoformat(view["plant"]["shift_start"])
        view["schedules"] = [dict(allocation_id="reserved", operation_id="other", order_id="external", quantity=1,
                                  resource_ids=[resource["resource_id"]], starts_at=origin.isoformat(),
                                  ends_at=(origin + timedelta(seconds=600)).isoformat())]
        self.assertEqual(datetime.fromisoformat(make_template(view, view["orders"][0]["order_id"])["starts_at"]), origin)
        graph = translate(view)
        plan = plan_schedule(graph, approval_lead_seconds=0)
        self.assertTrue(plan.feasible)
        self.assertTrue(verify_plan(plan, graph).verified)
        resource["shift_quota"] = 1
        self.assertIsNone(make_template(view, view["orders"][0]["order_id"]))
        limited = translate(view)
        self.assertEqual(plan_schedule(limited).status, "INFEASIBLE")
        self.assertFalse(verify_plan(plan, limited).verified)

    def test_twin_quota_blocks_second_unit_and_legacy_playback_shows_one_slot(self):
        view = twice_through_flow()
        view["resources"][0]["shift_quota"] = 1
        store = RunStore()
        run = store.create(view, [])
        self.assertEqual(run["metrics"]["candidate"]["throughput_units"], 1)
        del view["plant"]["capacity_semantics"]
        for row in view["resources"]:
            row.pop("shift_quota")
            row["capacity"] = 48
        view["snapshot_id"] = sha256_hex(view)
        run = store.create(view, [])
        self.assertEqual(run["metrics"]["candidate"]["throughput_units"], 2)
        stations = store.frame(run["run_id"], offset_s=0)["candidate"]["stations"]
        self.assertEqual({(r["capacity"], r["shift_quota"]) for r in stations}, {(1, 48)})


class InstanceContract(TestCase):
    def test_staging_refuses_reused_id_with_a_changed_route_version(self):
        graph, plan = checked(repeated_inspection())
        _, rows = _change_records(plan, graph, track_execution_window=True)
        old = replace(rows[1], route_version="old-revision")
        with self.assertRaisesRegex(ValueError, "identity changed"):
            _change_records(plan, replace(graph, executions={old.execution_id: old}))
        legacy = ExecutionRecord("e", "order", "inspect/U", "scheduled")
        self.assertTrue(same_instance(legacy, replace(legacy, unit_id="U")))
        self.assertFalse(same_instance(legacy, replace(legacy, unit_id="different", operation_instance_id="inspect/U")))

    def test_implicit_repeated_visits_have_matching_wire_solver_and_twin_defaults(self):
        view = repeated_inspection()
        del view["units"][0]["operation_instances"]
        graph, plan = checked(view)
        self.assertTrue(verify_plan(plan, graph).verified)
        expected = [("inspect/U", 1), ("inspect/U#2", 2)]
        inspections = [op for op in plan.operations if op.operation_id == "inspect"]
        self.assertEqual([(op.operation_instance_id, op.visit_index) for op in inspections], expected)
        allocations, records = _change_records(plan, graph, track_execution_window=True)
        view["schedules"] = outgoing(allocations, view, "schedule")
        view["executions"] = outgoing(records, view, "execution")
        self.assertCountEqual(identities(translate(view).executions.values()), identities(records))
        track = RunStore().create(view, view["schedules"])["tracks"]["candidate"]["operations"]
        self.assertCountEqual([(r["operation_instance_id"], r["visit_index"]) for r in track
                               if r["operation_id"] == "inspect"], expected)

    def test_discrete_repeated_route_produces_distinct_independently_verified_visits(self):
        view = repeated_inspection()
        graph, plan = checked(view)
        cert = verify_plan(plan, graph)
        self.assertTrue(cert.verified, cert.violations)
        self.assertEqual([o.operation_id for o in plan.operations], view["units"][0]["route"])
        self.assertEqual(identities(plan.operations), [(r["operation_id"], r["operation_instance_id"], "U",
                                                       r["visit_index"], r["route_version"])
                                                      for r in view["units"][0]["operation_instances"]])
        steps = list(plan.operations)
        steps[3] = replace(steps[3], operation_instance_id=steps[1].operation_instance_id)
        self.assertFalse(verify_plan(replace(plan, operations=steps), graph).verified)

    def test_mesh_of_native_and_wire_readbacks_preserves_completed_first_inspection(self):
        view = repeated_inspection()
        graph, plan = checked(view)
        reservations, dispatch = _change_records(plan, graph, track_execution_window=True)
        view["schedules"] = outgoing(reservations, view, "schedule")
        view["executions"] = outgoing(dispatch, view, "execution")
        source = [r for r in view["executions"] if r["operation_id"] == "inspect"]
        self.assertEqual([r["visit_index"] if "visit_index" in r else 1 for r in source], [1, 2])
        for row in view["executions"][:2]:
            row.update(state="completed", completed_quantity=1, actual_starts_at=row["starts_at"],
                       actual_ends_at=row["ends_at"])
        cutoff = view["executions"][1]["ends_at"]
        locked, revised = checked(view, as_of=cutoff)
        self.assertTrue(verify_plan(revised, locked).verified)
        aps, mes = _change_records(revised, locked, track_execution_window=True)
        self.assertCountEqual(identities(mes), identities(dispatch))
        self.assertCountEqual(identities(aps), identities(reservations))
        self.assertEqual(mes[1], locked.executions[source[0]["execution_id"]])
        self.assertNotEqual(mes[1].execution_id, mes[3].execution_id)
        self.assertEqual(outgoing(mes, view, "execution"), view["executions"])
        http = DispatchHttp()
        adapter = ERPNextDispatchAdapter("http://local", plant_namespace=PLANT, transport=http)
        adapter.write_executions(dispatch, adapter.read_versions(["SO-01"]))
        for row in http.rows.values():
            old = locked.executions[row["execution_id"]]
            if old.assignment_locked():
                http.touch(row, state=old.state, completed_quantity=old.completed_quantity,
                           actual_starts_at=old.actual_starts_at, actual_ends_at=old.actual_ends_at)
        history = deepcopy(http.rows[sha256_hex((PLANT, mes[1].execution_id))])
        _, receipt = adapter._prepare(mes, adapter.read_versions(["SO-01"]))
        self.assertNotIn(None, receipt.compensation["intended"].values())
        adapter.write_executions(mes, adapter.read_versions(["SO-01"]))
        self.assertEqual(http.rows[history["name"]], history)
        self.assertCountEqual(identities(adapter.read_executions()), identities(mes))

    def test_twin_has_five_physical_visits_and_keeps_the_two_inspections_separate(self):
        view = repeated_inspection()
        track = RunStore().create(view, [])["tracks"]["candidate"]["operations"]
        self.assertEqual(len(track), 5)
        first, again = sorted((r for r in track if r["operation_id"] == "inspect"), key=lambda r: r["visit_index"])
        self.assertEqual((first["operation_instance_id"], again["operation_instance_id"]), ("U-inspect-1", "U-inspect-2"))
        self.assertEqual((first["visit_index"], again["visit_index"]), (1, 2))
        self.assertGreater(again["start_s"], first["end_s"])

    def test_twin_station_events_bind_the_correct_visit_and_preserve_the_completed_first_visit(self):
        source = repeated_inspection()
        mirror = Mirror(snapshot_state(source))
        route = "ingest/station-events"
        event = dict(order_id="SO-01", operation_id="inspect", unit_id="U", occurred_at=source["as_of"],
                     stream_id="station", resource_id=source["resources"][0]["resource_id"])
        for sequence, (kind, n, qty) in enumerate([("operation_start", 1, 0), ("operation_complete", 1, 1),
                                                   ("operation_start", 2, 0)], 1):
            message = dict(event, event_id=f"evt-{sequence}", sequence_no=sequence, completed_quantity=qty,
                           visit_index=n, kind=kind)
            enriched, _ = mirror.normalized(route, message, False)
            mirror = mirror.apply(route, enriched)
        rows = mirror.state["executions"]
        self.assertEqual([(r["operation_instance_id"], r["route_version"], r["state"]) for r in rows],
                         [("U-inspect-1", "revision-2", "completed"), ("U-inspect-2", "revision-2", "running")])
        with self.assertRaisesRegex(ValueError, "visit_index"):
            mirror.normalized(route, dict(event, kind="operation_start"), False)

    def test_visit_indices_are_positive_integers_and_legacy_ids_are_deterministic(self):
        record = ExecutionRecord("event", "order", "inspect", "scheduled")
        self.assertTrue(record.operation_instance_id)
        self.assertEqual(record.operation_instance_id, replace(record, execution_id="other").operation_instance_id)
        self.assertNotEqual(record.operation_instance_id, replace(record, visit_index=2).operation_instance_id)
        for bad in (0, -1, True, 1.5):
            with self.subTest(visit_index=bad), self.assertRaises(ValueError):
                replace(record, visit_index=bad)
