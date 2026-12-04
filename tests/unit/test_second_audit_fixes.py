"""Regression tests for the second deep-audit security, recovery and safety fixes."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.request import ProxyHandler

from iuos.adapters import FuxaScadaAdapter, OpenPlcAdapter
from iuos.adapters._frepple_web import FreppleGridWriter
from iuos.app.config import load_config
from iuos.app.container import build_runtime
from iuos.app.dsh_bridge import DshSdkBridge
from iuos.app.events import EventBus
from iuos.domain import ApprovalStatus, OperationalState, ScheduleAllocation
from iuos.engine import ApprovalCoordinator, SagaWalStore, solve_schedule, sync_semantic_graph, verify_plan
from iuos.engine._approval_history import ApprovalHistory
from iuos.ring0 import Ring0Error, RustRing0Bridge
from tests.fakes.dsh_sdk import FakeDshProcess
from tests.fakes.industrial import build_fake_bundle, snapshots_at_shift_start
from tests.unit import test_adapters
from tests.unit.test_self_audit_fixes import IDLE_PROGRAM, _load_plc


class SecondAuditFixTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[2]
        self.temp = Path(self.enterContext(TemporaryDirectory(dir=self.root / ".tmp")))

    def test_direct_kernel_reads_local_credentials_only_for_matching_service(self):
        toml = self.temp / "iuos.toml"
        toml.write_bytes((self.root / "iuos.toml.example").read_bytes())
        erp = load_config(toml).raw_config["erpnext"]
        profile = self.temp / ".tmp/native/connections.json"
        profile.parent.mkdir(parents=True)
        profile.write_text(json.dumps({
            "erpnext": {"base_url": erp["base_url"], "api_key": "test-key", "api_secret": "test-secret"},
            "frepple": {"base_url": "http://127.0.0.1:1", "password": "other-instance"},
        }), encoding="utf-8")
        http = test_adapters.MemoryHttp({("GET", test_adapters.PING): {"message": "pong"}})
        adapter_factory = test_adapters.build_native_adapters
        with patch.dict(os.environ, {"IUOS_ERPNEXT_API_KEY": "override-key", "IUOS_ERPNEXT_API_SECRET": ""}):
            with patch("iuos.app.container.build_native_adapters") as factory:
                factory.side_effect = lambda *args, **kwargs: adapter_factory(*args, **kwargs, transport=http)
                ring0 = self.enterContext(RustRing0Bridge())
                runtime = build_runtime(load_config(toml), ring0=ring0)
                self.addCleanup(runtime.close)
                self.assertEqual(factory.call_args.kwargs["credential_fallback"], {
                    "IUOS_ERPNEXT_API_KEY": "test-key", "IUOS_ERPNEXT_API_SECRET": "test-secret",
                })
                self.assertTrue(runtime.adapters.order.health().ready)
                self.assertEqual(http.calls[0][2]["Authorization"], "token override-key:test-secret")
                self.assertEqual(os.environ["IUOS_ERPNEXT_API_SECRET"], "")

    def test_dsh_subprocess_strips_industrial_and_inactive_llm_secrets(self):
        spawned = []

        def spawn(command, **options):
            proc = FakeDshProcess(command, **options)
            spawned.append(proc)
            return proc

        env_vars = {
            "IUOS_APPROVAL_TOKEN": "op-secret",
            "IUOS_ERPNEXT_API_KEY": "erp-key",
            "IUOS_ERPNEXT_API_SECRET": "erp-secret",
            "IUOS_FREPPLE_PASSWORD": "aps-password",
            "IUOS_OPENPLC_PASSWORD": "plc-password",
            "CUSTOM_BACKEND_SECRET": "custom-secret",
            "DEEPSEEK_API_KEY": "deepseek-secret",
            "IUOS_LLM_API_KEY": "old-llm-secret",
        }
        with patch.dict(os.environ, env_vars), patch("iuos.app.dsh_bridge.dsh_command", return_value=["fake-dsh"]):
            cfg = load_config(self.root / "iuos.toml.example")
            raw = {**cfg.raw_config, "erpnext": {**cfg.raw_config["erpnext"], "api_key_env": "CUSTOM_BACKEND_SECRET"}}
            ring0 = self.enterContext(RustRing0Bridge())
            runtime = build_runtime(replace(cfg, state_dir=self.temp / "rt", raw_config=raw),
                                    adapters=build_fake_bundle(), ring0=ring0)
            self.addCleanup(runtime.close)
            self.assertIn("CUSTOM_BACKEND_SECRET", runtime.dsh_bridge._redacted_env)

            bridge = DshSdkBridge(self.temp / "dsh", self.root, EventBus(), lambda: "http://127.0.0.1:8000/mcp",
                                  process_factory=spawn, redacted_env=runtime.dsh_bridge._redacted_env)
            self.addCleanup(bridge.close)
            bridge.update_config({"provider_mode": "custom", "api": "openai-responses",
                                  "base_url": "https://model.example/v1", "model": "m1", "api_key": "active-custom-key"})
            sdk = bridge._launch()
            self.addCleanup(sdk.close)
            child_env = spawned[0].options["env"]
            for forbidden in ("IUOS_APPROVAL_TOKEN", "IUOS_ERPNEXT_API_KEY", "IUOS_ERPNEXT_API_SECRET",
                              "IUOS_FREPPLE_PASSWORD", "IUOS_OPENPLC_PASSWORD", "CUSTOM_BACKEND_SECRET",
                              "DEEPSEEK_API_KEY"):
                self.assertNotIn(forbidden, child_env)
            self.assertEqual(child_env["IUOS_LLM_API_KEY"], "active-custom-key")
            self.assertEqual(child_env["IUOS_MCP_URL"], "http://127.0.0.1:8000/mcp")

    def test_recovery_failure_never_reports_rolled_back_and_post_saga_error_keeps_outcome(self):
        with snapshots_at_shift_start():
            adapters = build_fake_bundle()
            ring0 = self.enterContext(RustRing0Bridge())
            history = ApprovalHistory(self.temp / "approvals.sqlite3")
            self.addCleanup(history.close)
            wal = SagaWalStore(self.temp / "saga.sqlite3")
            coordinator = ApprovalCoordinator(adapters, ring0, wal, "plant", history=history)
            graph = sync_semantic_graph("plant", adapters)
            plan = coordinator.register_plan(solve_schedule(graph, ["ORD-A"]))
            cert = coordinator.register_cert(verify_plan(plan, graph))

            # Trigger a RECOVERY_REQUIRED Saga (execution fails, schedule compensation fails).
            adapters.execution.fail_write = True
            adapters.schedule.fail_compensation = True
            t0 = coordinator.stage_dispatch(plan.plan_id, cert.cert_id)
            failed = coordinator.decide(t0.approval_id, True, "operator", "go")
            self.assertEqual(failed.status, ApprovalStatus.RECOVERY_REQUIRED)

            # 1) Token/lease failure during recovery must report RECOVERY_REQUIRED, NOT ROLLED_BACK.
            r1 = coordinator.stage_recovery(failed.tx_id, reason="retry 1")
            with patch.object(ring0, "verify_and_consume_token", side_effect=Ring0Error("lease lost")):
                outcome = coordinator.decide(r1.approval_id, True, "operator", "try")
            self.assertEqual(outcome.status, ApprovalStatus.RECOVERY_REQUIRED)

            # 2) Persistence failure on approval.dispatching during recovery must keep RECOVERY_REQUIRED.
            r2 = coordinator.stage_recovery(failed.tx_id, reason="retry 2")
            real_record = history.record

            def fail_on(target_action):
                def wrapped(bridge, actor, action, entry):
                    if action == target_action:
                        raise OSError("disk full")
                    return real_record(bridge, actor, action, entry)
                return wrapped

            with patch.object(history, "record", side_effect=fail_on("approval.dispatching")):
                with self.assertRaises(OSError):
                    coordinator.decide(r2.approval_id, True, "operator", "try")
            self.assertEqual(coordinator.get_ticket(r2.approval_id).status, ApprovalStatus.RECOVERY_REQUIRED)

            # 3) Persistence failure AFTER Saga commits must retain COMMITTED in memory (not stuck DISPATCHING).
            adapters.execution.fail_write = False
            adapters.schedule.fail_compensation = False
            adapters.schedule.records.clear()
            fresh_graph = sync_semantic_graph("plant", adapters)
            p2 = coordinator.register_plan(solve_schedule(fresh_graph, ["ORD-A"]))
            c2 = coordinator.register_cert(verify_plan(p2, fresh_graph))
            t2 = coordinator.stage_dispatch(p2.plan_id, c2.cert_id)
            with patch.object(history, "record", side_effect=fail_on("approval.committed")):
                with self.assertRaises(OSError):
                    coordinator.decide(t2.approval_id, True, "operator", "commit")
            saved = coordinator.get_ticket(t2.approval_id)
            self.assertEqual(saved.status, ApprovalStatus.COMMITTED)
            self.assertTrue(saved.receipts)

    def test_fuxa_incomplete_telemetry_preserves_running_state_for_standby_safety(self):
        shift = self.enterContext(snapshots_at_shift_start())
        server = test_adapters.OpenPlcTests()
        server.setUp()
        plc = OpenPlcAdapter(test_adapters.ORIGIN, transport=server.http, modbus=server.modbus,
                             resource_ids=("M1", "M2", "M3"))
        _load_plc(server, IDLE_PROGRAM)
        now = datetime.now(UTC).isoformat()
        project = {"devices": {"cell": {"tags": {
            "m1s": {"name": "M1 state"}, "m1t": {"name": "M1 temp"},
            "m2s": {"name": "M2 state"}, "m2t": {"name": "M2 temp"},
            "m3s": {"name": "M3 state"}, "m3t": {"name": "M3 temp"},
        }}}}
        values = [
            {"id": "m1s", "value": 0, "timestamp": now}, {"id": "m1t", "value": 350, "timestamp": now},
            {"id": "m2s", "value": 1, "timestamp": now}, {"id": "m2t", "value": None, "timestamp": now},
            {"id": "m3s", "value": 0, "timestamp": now}, {"id": "m3t", "value": 350, "timestamp": now},
        ]
        scada = FuxaScadaAdapter(test_adapters.ORIGIN, transport=test_adapters.MemoryHttp({
            ("GET", "/api/project"): project, ("GET", "/api/getTagValue"): values,
        }))
        adapters = replace(build_fake_bundle(), telemetry=scada, control=plc)
        graph = sync_semantic_graph("plant", adapters)
        m2_sample = next(s for s in graph.telemetry if s.resource_id == "M2")
        self.assertEqual(m2_sample.state, OperationalState.RUNNING)
        self.assertIs(m2_sample.measurements["stale"], True)
        self.assertFalse(graph.resources["M2"].is_available())
        plan = solve_schedule(graph, ["ORD-A"])
        cert = verify_plan(plan, graph, include_plc_codegen=True)
        self.assertEqual(cert.smt_status, "SAT")
        self.assertEqual((cert.counterexample["invariant"], cert.counterexample["resource_id"]), ("standby_stopped", "M2"))

        # Reversed external schedule on standby M2 must also be rejected.
        idle_m2 = replace(m2_sample, state=OperationalState.IDLE, observed_at=now, measurements={"spindle_temp_c": 35.0})
        reversed_alloc = ScheduleAllocation("bad-win", "ORD-B", "cut", ("M2",),
                                            (shift - timedelta(minutes=10)).isoformat(),
                                            (shift - timedelta(minutes=20)).isoformat(), -10, -20)
        graph_rev = replace(graph, telemetry=tuple(idle_m2 if s.resource_id == "M2" else s for s in graph.telemetry),
                            schedules={"bad-win": reversed_alloc})
        rev_cert = verify_plan(plan, graph_rev, include_plc_codegen=True)
        self.assertEqual(rev_cert.smt_status, "SAT")
        self.assertEqual((rev_cert.counterexample["invariant"], rev_cert.counterexample["resource_id"]),
                         ("standby_stopped", "M2"))

    def test_frepple_grid_writer_bypasses_system_proxy_only_for_loopback(self):
        seen = []

        def fake_opener(*handlers):
            seen.append(handlers)
            raise RuntimeError("stop after build_opener")

        with patch("iuos.adapters._frepple_web.build_opener", side_effect=fake_opener):
            for base, expect_proxy_bypass in (("http://127.0.0.1:28085", True), ("http://frepple.plant:8000", False)):
                seen.clear()
                with self.assertRaisesRegex(RuntimeError, "stop"):
                    FreppleGridWriter(base, "u", "p")._session()
                self.assertEqual(any(isinstance(h, ProxyHandler) for h in seen[0]), expect_proxy_bypass)
