"""Regression tests reproducing and verifying all six production-audit bug fixes."""

from base64 import b64encode
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from iuos.adapters import ERPNextMesAdapter, ERPNextOrderAdapter, FuxaScadaAdapter, HttpResponse, OpenPlcAdapter
from iuos.domain import ApprovalStatus, OperationalState, SagaStatus, ScheduleAllocation, TelemetrySample, WorkOrder
from iuos.engine import ApprovalCoordinator, SagaWalStore, diagnose_graph, solve_schedule, sync_semantic_graph, verify_plan
from iuos.ports import AdapterBundle
from iuos.ring0 import RustRing0Bridge
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start
from tests.fakes.frepple import make_frepple as _make_frepple
from tests.fakes.native_transport import CARDS, MemoryHttp, MemoryModbus, ORDERS, ORIGIN, PING


from deploy.bootstrap.compile_openplc import DEFAULT_MODBUS


def _package_zip(source):
    buf = BytesIO()
    with ZipFile(buf, "w") as archive:
        archive.writestr("conf/modbus_slave.json", json.dumps(DEFAULT_MODBUS))
        archive.writestr("program.st", source)
    return buf.getvalue()


def _snapshot_b64(source):
    buf = BytesIO()
    with ZipFile(buf, "w") as archive:
        archive.writestr("program.st", source)
        archive.writestr("program.zip", _package_zip(source))
    return b64encode(buf.getvalue()).decode()


class AuditBugFixTests(unittest.TestCase):
    def setUp(self):
        self.shift = self.enterContext(snapshots_at_shift_start())

    def _coordinator(self, adapters):
        ring0 = self.enterContext(RustRing0Bridge())
        root = Path(__file__).resolve().parents[2]
        temp = Path(self.enterContext(TemporaryDirectory(dir=root / ".tmp")))
        wal = SagaWalStore(temp / "saga.sqlite3")
        return ApprovalCoordinator(adapters, ring0, wal, "plant"), wal, ring0

    def test_bug1_frepple_rollback_failure_marks_recovery_required_and_recovers(self):
        fake = build_fake_bundle()
        rows = {}
        aps, flags = _make_frepple(rows, corrupt_post=True, fail_delete=True)
        aps.read_resources = fake.schedule.read_resources
        adapters = replace(fake, schedule=aps)
        coordinator, wal, _ = self._coordinator(adapters)
        graph = sync_semantic_graph("plant", adapters)
        plan = coordinator.register_plan(solve_schedule(graph, ["ORD-A"]))
        cert = coordinator.register_cert(verify_plan(plan, graph))
        ticket = coordinator.stage_dispatch(plan.plan_id, cert.cert_id, reason="replan")

        result = coordinator.decide(ticket.approval_id, True, "operator", "go")
        self.assertEqual(result.status, ApprovalStatus.RECOVERY_REQUIRED)
        self.assertTrue(rows, "leftover frePPLe record still exists after failed DELETE")
        tx = wal.get_transaction(result.tx_id)
        self.assertEqual(tx.status, SagaStatus.RECOVERY_REQUIRED)
        self.assertEqual(tx.steps[0].status, SagaStatus.RECOVERY_REQUIRED)
        self.assertIsNotNone(tx.steps[0].receipt)
        self.assertIn("frePPLe rollback failed", tx.steps[0].error)

        recovery = coordinator.stage_recovery(result.tx_id, reason="clean leftover")
        flags["fail_delete"] = False
        recovered = coordinator.decide(recovery.approval_id, True, "operator", "retry delete")
        self.assertEqual(recovered.status, ApprovalStatus.ROLLED_BACK)
        self.assertFalse(rows)
        self.assertEqual(wal.get_transaction(result.tx_id).status, SagaStatus.ROLLED_BACK)

    def test_bug1_mes_rollback_failure_compensates_schedule_and_marks_recovery_required(self):
        fake = build_fake_bundle()
        card = {"name": "JC-1", "work_order": "ORD-A", "operation": "cut", "status": "Open",
                "total_completed_qty": 0, "workstation": "OLD", "modified": "2026-12-01 08:00:00",
                "custom_iuos_process_version": "v1"}
        card2 = {"name": "JC-2", "work_order": "ORD-A", "operation": "inspect", "status": "Open",
                 "total_completed_qty": 0, "workstation": "OLD", "modified": "2026-12-01 08:00:00",
                 "custom_iuos_process_version": "v1"}
        cards = {"JC-1": card, "JC-2": card2}
        fail_restore = {"on": True}

        def put(name):
            def handler(_, body):
                row = cards[name]
                if fail_restore["on"] and name == "JC-1" and body["workstation"] == "OLD":
                    return HttpResponse(500, b"restore error", {})
                if name == "JC-2":
                    row.update(workstation="WRONG", modified=row["modified"] + "x")
                    return {"data": dict(row)}
                row.update(body, modified=row["modified"] + "1")
                return {"data": dict(row)}
            return handler

        http = MemoryHttp({
            ("GET", PING): {"message": "pong"}, ("GET", CARDS): {"data": list(cards.values())},
            ("GET", CARDS + "/JC-1"): lambda *_: {"data": cards["JC-1"]},
            ("GET", CARDS + "/JC-2"): lambda *_: {"data": cards["JC-2"]},
            ("PUT", CARDS + "/JC-1"): put("JC-1"), ("PUT", CARDS + "/JC-2"): put("JC-2"),
        })
        mes = ERPNextMesAdapter(ORIGIN, transport=http)
        adapters = replace(fake, execution=mes)
        coordinator, wal, _ = self._coordinator(adapters)
        graph = sync_semantic_graph("plant", adapters)
        plan = coordinator.register_plan(solve_schedule(graph, ["ORD-A"]))
        cert = coordinator.register_cert(verify_plan(plan, graph))
        ticket = coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
        result = coordinator.decide(ticket.approval_id, True, "operator", "go")
        self.assertEqual(result.status, ApprovalStatus.RECOVERY_REQUIRED)
        self.assertFalse(fake.schedule.records, "earlier schedule step must still roll back")
        tx = wal.get_transaction(result.tx_id)
        self.assertEqual((tx.steps[0].status, tx.steps[1].status), (SagaStatus.ROLLED_BACK, SagaStatus.RECOVERY_REQUIRED))

        fail_restore["on"] = False
        http.routes["PUT", CARDS + "/JC-2"] = lambda _, body: (
            cards["JC-2"].update(body, modified=cards["JC-2"]["modified"] + "1") or {"data": dict(cards["JC-2"])}
        )
        recovery = coordinator.stage_recovery(result.tx_id)
        self.assertEqual(coordinator.decide(recovery.approval_id, True, "operator", "recover").status,
                         ApprovalStatus.ROLLED_BACK)
        self.assertEqual((cards["JC-1"]["workstation"], cards["JC-2"]["workstation"]), ("OLD", "OLD"))

    def test_bug2_stale_scada_blocks_solver_verifier_and_approval(self):
        fake = build_fake_bundle()
        now = datetime.now(UTC)
        stale_ts = int((now - timedelta(minutes=5)).timestamp() * 1000)
        fresh_ts = int(now.timestamp() * 1000)
        values = {"state": "Running", "spindle_temp_c": 45.0, "alarm_code": 0, "power_kw": 3.0}
        project = {"devices": {rid: {"name": rid, "tags": {
            f"{rid}-{name}": {"name": name} for name in values}} for rid in ("M1", "M2", "M3")}}
        stale_flag = {"M1": True}

        def read_tags(query, _):
            rows = []
            for key in json.loads(query["ids"][0]):
                rid, name = key.split("-", 1)
                ts = stale_ts if (rid == "M1" and stale_flag["M1"]) else fresh_ts
                rows.append({"id": key, "value": values[name], "timestamp": ts})
            return rows

        scada = FuxaScadaAdapter(ORIGIN, poll_stale_seconds=10.0, transport=MemoryHttp({
            ("GET", "/api/settings"): {}, ("GET", "/api/project"): project, ("GET", "/api/getTagValue"): read_tags,
        }))
        adapters = replace(fake, telemetry=scada)
        graph = sync_semantic_graph("plant", adapters)
        self.assertEqual(graph.resources["M1"].state, OperationalState.DEGRADED)
        self.assertFalse(graph.resources["M1"].is_available())
        self.assertFalse(solve_schedule(graph, ["ORD-A"]).feasible)

        stale_flag["M1"] = False
        fresh_graph = sync_semantic_graph("plant", adapters)
        plan = solve_schedule(fresh_graph, ["ORD-A"])
        cert = verify_plan(plan, fresh_graph)
        self.assertTrue(cert.verified)

        # Defense-in-depth: Z3 must reject stale telemetry even if resource.state still says RUNNING.
        manual_stale = TelemetrySample("M1", (now - timedelta(minutes=5)).isoformat(),
                                       OperationalState.RUNNING, {"spindle_temp_c": 45.0, "stale": True})
        tampered = replace(fresh_graph, telemetry=(manual_stale,) + tuple(
            s for s in fresh_graph.telemetry if s.resource_id != "M1"))
        refuted = verify_plan(plan, tampered)
        self.assertEqual(refuted.smt_status, "SAT")
        self.assertEqual(refuted.counterexample["invariant"], "resource_available")

        coordinator, _, _ = self._coordinator(adapters)
        coordinator.register_plan(plan)
        coordinator.register_cert(cert)
        ticket = coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
        stale_flag["M1"] = True
        fake.schedule.events.clear()
        aborted = coordinator.decide(ticket.approval_id, True, "operator", "go")
        self.assertEqual(aborted.status, ApprovalStatus.ROLLED_BACK)
        self.assertIn("Live verification failed (SAT)", aborted.decision_note)
        self.assertFalse([e for e in fake.schedule.events if not e.endswith(".read")])
        fake.schedule.records["alloc-stale"] = ScheduleAllocation(
            "alloc-stale", "ORD-A", "cut", ("M1",), "08:00", "08:20", 0, 20,
        )
        stale_diag = diagnose_graph(sync_semantic_graph("plant", adapters))
        self.assertTrue(stale_diag["capability_gaps"])
        self.assertTrue(stale_diag["allocation_faults"][0]["stale"])

    def test_bug3_partial_replan_prevents_cross_order_machine_double_booking(self):
        start_today = self.shift
        old_day = start_today - timedelta(days=5)
        existing_today = ScheduleAllocation("alloc-b", "ORD-B", "cut", ("M1",),
                                            start_today.isoformat(), (start_today + timedelta(minutes=20)).isoformat(), 0, 20)
        existing_old = ScheduleAllocation("alloc-old", "ORD-OLD", "cut", ("M1",),
                                          old_day.isoformat(), (old_day + timedelta(minutes=20)).isoformat(), 0, 20)
        adapters = build_fake_bundle(allocations=(existing_today, existing_old))

        scoped = sync_semantic_graph("plant", adapters, order_ids=("ORD-A",))
        self.assertIn("alloc-b", scoped.schedules)
        plan = solve_schedule(scoped, ["ORD-A"])
        self.assertTrue(plan.feasible)
        cut = next(op for op in plan.operations if op.operation_id == "cut")
        self.assertGreaterEqual(cut.start_min, 20)
        self.assertTrue(verify_plan(plan, scoped).verified)

        overlapping = replace(plan, operations=(
            replace(cut, start_min=0, end_min=20, starts_at=start_today.isoformat(),
                    ends_at=(start_today + timedelta(minutes=20)).isoformat()),
            *(op for op in plan.operations if op.operation_id != "cut"),
        ))
        cert = verify_plan(overlapping, scoped)
        self.assertEqual(cert.smt_status, "SAT")
        self.assertIn("non_overlap", [v["invariant"] for v in cert.counterexample["violations"]])

        # Historical allocations from 5 days ago must not block today's shift.
        history_only = build_fake_bundle(allocations=(existing_old,))
        hist_graph = sync_semantic_graph("plant", history_only, order_ids=("ORD-A",))
        hist_plan = solve_schedule(hist_graph, ["ORD-A"])
        empty_graph = replace(hist_graph, schedules={})
        self.assertEqual(hist_plan.operations, solve_schedule(empty_graph, ["ORD-A"]).operations)
        self.assertTrue(verify_plan(hist_plan, hist_graph).verified)

        # Conflict introduced between staging and decision must abort before writing.
        clean = build_fake_bundle()
        coordinator, _, _ = self._coordinator(clean)
        g0 = sync_semantic_graph("plant", clean, order_ids=("ORD-A",))
        p0 = coordinator.register_plan(solve_schedule(g0, ["ORD-A"]))
        c0 = coordinator.register_cert(verify_plan(p0, g0))
        ticket = coordinator.stage_dispatch(p0.plan_id, c0.cert_id)
        clean.schedule.records["alloc-b"] = existing_today
        clean.schedule.events.clear()
        self.assertEqual(coordinator.decide(ticket.approval_id, True, "operator", "go").status,
                         ApprovalStatus.ROLLED_BACK)
        self.assertFalse([e for e in clean.schedule.events if not e.endswith(".read")])

    def test_bug4_shared_openplc_controller_commits_multi_machine_plan_atomically(self):
        fake = build_fake_bundle()
        idle = "PROGRAM IdleCell\nVAR Idle : BOOL; END_VAR\nIdle := TRUE;\nEND_PROGRAM\n"
        state = {"snapshot": _snapshot_b64(idle), "running": True, "uploads": []}

        def upload(_, body):
            mime = http.calls[-1][2]["Content-Type"]
            parts = list(BytesParser(policy=policy.default).parsebytes(
                f"Content-Type: {mime}\r\n\r\n".encode() + body).iter_parts())
            blob = parts[1].get_payload(decode=True)
            with ZipFile(BytesIO(blob)) as archive:
                state["uploads"].append(archive.read("program.st").decode())
            state["running"] = False
            state["snapshot"] = b64encode(blob).decode()
            return {"UploadFileFail": "", "CompilationStatus": "COMPILING"}

        def start(*_):
            state["running"] = True
            return {"status": "START:OK"}

        http = MemoryHttp({
            ("POST", "/api/login"): {"access_token": "tok"},
            ("GET", "/api/status"): lambda *_: {"status": "STATUS:RUNNING" if state["running"] else "STATUS:STOPPED"},
            ("GET", "/api/project-snapshot"): lambda *_: {"contentBase64": state["snapshot"]},
            ("GET", "/api/compilation-status"): {"status": "SUCCESS"},
            ("GET", "/api/start-plc"): start, ("POST", "/api/upload-file"): upload,
        })
        plc = OpenPlcAdapter(ORIGIN, transport=http, modbus=MemoryModbus(), resource_ids=("M1", "M3"))
        adapters = AdapterBundle(fake.order, fake.process, fake.schedule, fake.execution, fake.telemetry, plc)
        coordinator, wal, _ = self._coordinator(adapters)
        graph = sync_semantic_graph("plant", adapters)
        plan = coordinator.register_plan(solve_schedule(graph, ["ORD-A"]))
        cert = coordinator.register_cert(verify_plan(plan, graph, include_plc_codegen=True))
        with patch.object(plc._program, "compile", side_effect=lambda src, _prior: _package_zip(src)):
            ticket = coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
            committed = coordinator.decide(ticket.approval_id, True, "operator", "deploy cell")
        self.assertEqual(committed.status, ApprovalStatus.COMMITTED, committed.decision_note)
        self.assertEqual(len(state["uploads"]), 1)
        self.assertEqual(state["uploads"][0], cert.structured_text)
        self.assertEqual(state["uploads"][0].count("PROGRAM IUOS_"), 2)
        tx = wal.get_transaction(committed.tx_id)
        self.assertEqual(tx.steps[-1].step_id, "control:M1,M3")
        self.assertEqual(tx.steps[-1].status, SagaStatus.COMMITTED)

    def test_bug5_calendar_due_date_enforced_by_solver_and_z3(self):
        http = MemoryHttp({("GET", PING): {"message": "pong"}, ("GET", ORDERS): {"data": [{
            "name": "ORD-A", "production_item": "PART-A", "qty": 1.0, "bom_no": "PROC-A",
            "expected_delivery_date": "2026-11-29", "sales_order": "SO-1",
        }]}})
        erp = ERPNextOrderAdapter(ORIGIN, transport=http)
        (overdue,) = erp.read_orders(["ORD-A"])
        self.assertEqual(overdue.due_at, "2026-11-29")
        adapters = build_fake_bundle(orders=[overdue])
        dec1 = "2026-12-01T08:00:00+00:00"
        graph = replace(sync_semantic_graph("plant", adapters), synced_at=dec1)

        infeasible = solve_schedule(graph, ["ORD-A"])
        self.assertFalse(infeasible.feasible)
        self.assertIn("deadline missed", infeasible.rejected_candidates["ORD-A"])

        future_order = WorkOrder("ORD-A", "PART-A", 1, "PROC-A", "2026-12-03", due_minutes=959)
        future_graph = replace(graph, orders={"ORD-A": future_order})
        plan_dec1 = solve_schedule(future_graph, ["ORD-A"])
        self.assertTrue(plan_dec1.feasible)
        self.assertTrue(verify_plan(plan_dec1, future_graph).verified)

        refuted = verify_plan(plan_dec1, graph)
        self.assertEqual(refuted.smt_status, "SAT")
        self.assertIn("deadline", [v["invariant"] for v in refuted.counterexample["violations"]])

    def test_bug6_expired_approval_transitions_on_read_and_list(self):
        adapters = build_fake_bundle()
        coordinator, _, ring0 = self._coordinator(adapters)
        graph = sync_semantic_graph("plant", adapters)
        plan = coordinator.register_plan(solve_schedule(graph, ["ORD-A"]))
        cert = coordinator.register_cert(verify_plan(plan, graph))
        clock = {"now": datetime.fromisoformat(graph.synced_at).timestamp()}

        with patch("iuos.engine.approval.time", side_effect=lambda: clock["now"]):
            t1 = coordinator.stage_dispatch(plan.plan_id, cert.cert_id, ttl_seconds=60)
            t2 = coordinator.stage_dispatch(plan.plan_id, cert.cert_id, ttl_seconds=60)
            self.assertEqual(coordinator.get_ticket(t1.approval_id).status, ApprovalStatus.PENDING)
            clock["now"] += 61.0
            self.assertEqual(coordinator.get_ticket(t1.approval_id).status, ApprovalStatus.EXPIRED)
            listed = {item.approval_id: item.status for item in coordinator.list_tickets()}
            self.assertEqual(listed, {t1.approval_id: ApprovalStatus.EXPIRED, t2.approval_id: ApprovalStatus.EXPIRED})
            with self.assertRaisesRegex(ValueError, "already resolved: expired"):
                coordinator.decide(t1.approval_id, True, "operator", "too late")
        self.assertIn("approval.expired", [entry.action for entry in ring0.list_audit()])
        self.assertTrue(ring0.verify_audit_chain())
