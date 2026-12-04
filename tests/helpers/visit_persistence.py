"""Replay two approved dispatches through real adapter interfaces on one versioned rework cut."""

from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from iuos.adapters.southbound_records import outgoing
from iuos.domain import sha256_hex
from iuos.engine import ApprovalCoordinator, SagaWalStore, plan_schedule, verify_plan
from iuos.ports import AdapterBundle
from iuos.ring0 import RustRing0Bridge
from tests.fakes.coverage_cases import JOB, checked_graph, stamp
from tests.helpers.rework_cases import rework_view


def persistence_view(order_id, plant):
    view = rework_view(JOB)
    unit, = view["units"]
    unit["order_id"] = order_id
    unit["route_version"] = "issue-1"
    for binding in unit["operation_instances"][:-1]:
        binding["route_version"] = "issue-1"
    view["orders"][0].update(order_id=order_id, process_version="process-1")
    view["plant"]["plant_namespace"] = view["plant_namespace"] = plant
    view["revisions"] = {f"order:{order_id}": "initial"}
    return view


def native_cut(view, ports):
    cut = deepcopy(view)
    orders = [v["order_id"] for v in cut["orders"]]
    for port, group, target in ((ports.execution, "executions", "execution"), (ports.schedule, "schedules", "schedule")):
        records, revisions = port.read_snapshot(orders)
        cut[group] = outgoing((r for r in records if r.order_id in orders), cut, target)
        cut["revisions"].update({target + ":" + key: value for key, value in revisions.items()})
    cut["snapshot_id"] = sha256_hex(cut)
    return checked_graph(cut)


def exercise_rolling_visits(test, view, open_ports, report):
    schedule, execution = open_ports()
    bundle = AdapterBundle(None, None, schedule, execution, None, None)
    order = view["orders"][0]["order_id"]
    with TemporaryDirectory(dir=Path(__file__).resolve().parents[2] / ".tmp") as scratch, RustRing0Bridge() as ring:
        def read(*_):
            return native_cut(view, bundle)

        coord = ApprovalCoordinator(bundle, ring, SagaWalStore(Path(scratch) / "wal.sqlite3"),
                                    view["plant_namespace"], sync_graph=read)

        def approve(at):
            graph = read()
            plan = plan_schedule(graph, objective="makespan", approval_lead_seconds=0, as_of=stamp(view, at))
            cert = verify_plan(plan, graph)
            test.assertTrue(cert.verified, cert.violations)
            coord.register_plan(plan)
            coord.register_cert(cert)
            ticket = coord.stage_dispatch(plan.plan_id, cert.cert_id)
            result = coord.decide(ticket.approval_id, True, "validation-workstation")
            if result.status.value != "committed":
                test.fail(str(coord.wal_store.get_transaction(result.tx_id)))
            return ticket.approval_id

        first = approve(0)
        _, reader = open_ports()
        original = sorted(reader.read_executions([order]), key=lambda r: r.starts_at)
        test.assertEqual([r.operation_id for r in original], ["prepare", "inspect", "repair", "inspect", "trim"])
        for row in original[:4]:
            report(row, "start", row.starts_at)
            if row.visit_index != 2:
                report(row, "complete", row.ends_at)
        locked = {r.execution_id: r for r in reader.read_executions([order]) if r.assignment_locked()}
        test.assertEqual(len(locked), 4)
        view["orders"][0]["process_version"] = "process-2"
        view["units"][0]["route_version"] = "revision-2"
        for binding in view["units"][0]["operation_instances"]:
            binding["route_version"] = "revision-2"
        view["revisions"]["order:" + order] = "rolling"
        view["as_of"] = view["captured_at"] = stamp(view, 7)
        second = approve(7)
        test.assertNotEqual(first, second)
        aps_reader, mes_reader = open_ports()
        final = {r.execution_id: r for r in mes_reader.read_executions([order])}
        bookings = aps_reader.read_allocations([order])
        test.assertEqual(locked, {key: final[key] for key in locked})
        test.assertEqual({r.operation_instance_id for r in bookings}, {r.operation_instance_id for r in original})
        test.assertEqual(set(final), {r.execution_id for r in original})
        test.assertEqual(final[original[-1].execution_id].process_version, "process-2")
        test.assertEqual(final[original[-1].execution_id].route_version, "revision-2")
        facts = sorted(locked.values(), key=lambda r: r.starts_at)[1:]
        test.assertEqual([(r.operation_id, r.visit_index, r.state, r.completed_quantity) for r in facts], [
            ("inspect", 1, "completed", 1), ("repair", 1, "completed", 1), ("inspect", 2, "running", 0)])
        test.assertTrue(all(r.process_version == "process-1" and r.route_version == "issue-1" for r in facts))
        return dict(approval_ids=[first, second], facts=[asdict(r) for r in facts],
                    allocation_count=len(bookings), execution_count=len(final))
