"""Exercise a fresh IUOS HTTP kernel against the live Docker applications."""

from dataclasses import replace
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from secrets import token_urlsafe
from shutil import rmtree
from threading import Thread
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "iuos.toml.example").is_file())


@unittest.skipUnless(os.environ.get("IUOS_RUN_NATIVE_INTEGRATION") == "1", "native Docker integration is opt-in")
class NativeStackE2E(unittest.TestCase):
    def setUp(self):
        from iuos.app.config import load_config
        from iuos.app.container import build_runtime
        from iuos.app.http_api import create_http_server

        path = Path(os.environ.get("IUOS_NATIVE_INTEGRATION_CONFIG", ROOT / "iuos.toml"))
        state = ROOT / ".tmp/native" / f"e2e-{uuid4().hex}"
        state.mkdir(parents=True)
        self.addCleanup(rmtree, state)
        config = replace(getattr(self, "config_override", None) or load_config(path), state_dir=state)
        self.operator_token = token_urlsafe(32)
        self.runtime = build_runtime(config, approval_secret=self.operator_token)
        self.addCleanup(self.runtime.close)
        self.adapters = self.runtime.adapters
        server = self.enterContext(create_http_server(self.runtime, host="127.0.0.1", port=0))
        self.port = server.server_port
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        self.session = None
        self.request_id = 0

    def _request(self, method, path, body=None, headers=None, status=200):
        headers = dict(headers or {})
        if body is not None:
            body = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn = HTTPConnection("127.0.0.1", self.port, timeout=750)
        try:
            conn.request(method, path, body=body, headers=headers)
            with conn.getresponse() as response:
                raw = response.read()
                self.assertEqual(response.status, status, raw[:600])
                return response.headers, json.loads(raw) if raw else None
        finally:
            conn.close()

    def _mcp(self, method, params=None, *, notification=False):
        self.request_id += 1
        request = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notification:
            request["id"] = self.request_id
        headers = {"Accept": "application/json, text/event-stream"}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        return self._request("POST", "/mcp", request, headers, 202 if notification else 200)

    def _tool(self, name, **arguments):
        if not self.session:
            headers, init = self._mcp("initialize", {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "iuos-native-e2e", "version": "1"},
            })
            self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
            self.session = headers["Mcp-Session-Id"]
            self.assertTrue(self.session)
            self._mcp("notifications/initialized", notification=True)
        _, response = self._mcp("tools/call", {"name": name, "arguments": arguments})
        self.assertNotIn("error", response)
        result = response["result"]
        self.assertFalse(result["isError"], result["content"])
        return result["structuredContent"]

    def _seeded_order(self):
        external = os.environ.get("IUOS_NATIVE_INTEGRATION_ORDER")
        if external:
            return external
        profile = ROOT / ".tmp/native/connections.json"
        self.assertTrue(profile.is_file(), "Seed a scenario or set IUOS_NATIVE_INTEGRATION_ORDER")
        names = json.loads(profile.read_text(encoding="utf-8"))["erpnext"]["work_orders"]
        orders = self.adapters.order.read_orders(names)
        processes = {p.process_id: p for p in self.adapters.process.read_processes([o.process_id for o in orders])}
        for order in orders:
            if order.process_id in processes and len(processes[order.process_id].operations) == 1:
                return order.order_id
        self.fail("Seed at least one work order with a single PLC-controlled operation")

    def _plan_and_verify(self, order):
        plan = self._tool("iuos_plan_schedule", work_order_ids=[order], horizon_min=480)
        self.assertTrue(plan["feasible"], plan)
        self.assertEqual({op["order_id"] for op in plan["operations"]}, {order})
        cert = self._tool("iuos_verify_plan", plan_id=plan["plan_id"], include_plc_codegen=True)
        self.assertEqual(cert["smt_status"], "UNSAT", cert)
        self.assertTrue(cert["verified"])
        self.assertTrue(cert["st_interlocks_proved"])
        self.assertTrue(cert["structured_text"])
        return plan, cert

    def _stage(self, order, *, deploy_plc):
        plan, cert = self._plan_and_verify(order)
        if deploy_plc:
            selected = {rid for op in plan["operations"] for rid in op["resource_ids"]}
            managed = {row.resource_id for row in self.adapters.control.read_control()}
            self.assertEqual(set(cert["standby_resources"]), managed - selected)
        if not deploy_plc:
            cert = self._tool("iuos_verify_plan", plan_id=plan["plan_id"], include_plc_codegen=False)
            self.assertEqual(cert["smt_status"], "UNSAT", cert)
        ticket = self._tool("iuos_stage_dispatch", plan_id=plan["plan_id"], cert_id=cert["cert_id"],
                            reason="Native Docker integration fixture")
        self.assertEqual(ticket["status"], "pending")
        approval_id = ticket["approval_id"]
        self.addCleanup(self._compensate_transaction, approval_id)
        return approval_id, deploy_plc

    def _decide(self, approval_id, *, authenticated=True):
        headers = {"X-IUOS-Approval-Token": self.operator_token} if authenticated else {}
        return self._request("POST", f"/api/v1/approvals/{approval_id}/decision",
                             {"approved": True, "actor": "native-e2e"}, headers,
                             200 if authenticated else 401)[1]

    def _compensate_transaction(self, approval_id):
        try:
            tx = self.runtime.wal_store.get_transaction(f"saga-{approval_id}")
        except KeyError:
            return
        errors = []
        for step in reversed(tx.steps):
            if step.receipt is None or step.status == "rolled_back":
                continue
            try:
                getattr(self.adapters, step.adapter).compensate(step.receipt)
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise ExceptionGroup("Native integration compensation failed", errors)

    def _versions(self, order):
        return {
            "schedule": self.adapters.schedule.read_versions([order]),
            "execution": self.adapters.execution.read_versions([order]),
            "control": {row.resource_id: row.program_version for row in self.adapters.control.read_control()},
        }

    def _rows(self, order):
        return (
            {row.allocation_id: row for row in self.adapters.schedule.read_allocations([order])},
            {row.execution_id: row for row in self.adapters.execution.read_executions([order])},
        )

    def _assert_restored(self, order, original_rows, original_versions, written):
        self.assertEqual(self._rows(order), original_rows)
        versions = self._versions(order)
        self.assertEqual(versions["control"], original_versions["control"])
        if not original_rows[0]:
            self.assertEqual(versions["schedule"], original_versions["schedule"])
        else:
            self.assertNotEqual(versions["schedule"], written["schedule"])
        # Frappe updates modified on every save, including restoration of the previous fields.
        self.assertNotEqual(versions["execution"], written["execution"])
        self.assertNotEqual(versions["execution"], original_versions["execution"])

    def test_health_and_mcp_snapshot_diagnose(self):
        _, health = self._request("GET", "/api/health")
        self.assertIs(health["ok"], True, health)
        self.assertIs(health["ring0_chain_valid"], True)
        self.assertEqual(set(health["adapters"]), {"order", "process", "schedule", "execution", "telemetry", "control"})
        self.assertTrue(all(adapter["ready"] for adapter in health["adapters"].values()), health)
        order = self._seeded_order()
        snapshot = self._tool("iuos_snapshot", work_order_ids=[order])
        self.assertEqual(set(snapshot["orders"]), {order})
        self.assertTrue(snapshot["processes"] and snapshot["resources"] and snapshot["executions"])
        self.assertTrue(snapshot["telemetry"] and snapshot["control"])
        diagnosis = self._tool("iuos_diagnose", work_order_ids=[order])
        self.assertIsInstance(diagnosis["capability_gaps"], list)
        self.assertFalse(diagnosis["capability_gaps"], diagnosis)

    def test_approval_commit_read_back_and_restore(self):
        order = self._seeded_order()
        before, versions = self._rows(order), self._versions(order)
        with_plc = bool(self.runtime.config.raw_config["openplc"].get("compiler_command"))
        approval_id, with_plc = self._stage(order, deploy_plc=with_plc)
        self._decide(approval_id, authenticated=False)
        self.assertEqual(self._tool("iuos_approval_status", approval_id=approval_id)["status"], "pending")
        self.assertEqual(self._versions(order), versions)
        ticket = self._decide(approval_id)
        self.assertEqual(ticket["status"], "committed", ticket["decision_note"])
        tx = self.runtime.wal_store.get_transaction(ticket["tx_id"])
        steps = ("schedule", "execution", "control") if with_plc else ("schedule", "execution")
        self.assertEqual(tuple(step.adapter for step in tx.steps), steps)
        self.assertEqual(tuple(receipt["adapter"] for receipt in ticket["receipts"]), steps)
        read_back = self._versions(order)
        for step in tx.steps:
            self.assertEqual(step.status, "committed")
            receipt = step.receipt
            self.assertTrue(receipt.after_versions)
            for key, version in receipt.after_versions.items():
                self.assertEqual(read_back[step.adapter][key], version)
                self.assertEqual(receipt.before_versions[key], versions[step.adapter][key])
        self._compensate_transaction(approval_id)
        self._assert_restored(order, before, versions, read_back)

    def test_failed_plc_step_rolls_back_live_aps_and_mes(self):
        from iuos.adapters import AdapterError

        order = self._seeded_order()
        before, versions = self._rows(order), self._versions(order)
        approval_id, _ = self._stage(order, deploy_plc=True)
        during = {}
        error = "Injected OpenPLC compiler failure for native Saga E2E"

        def fail_plc(*args):
            during.update(self._versions(order))
            raise AdapterError(error)

        with patch.object(self.adapters.control._program, "compile", side_effect=fail_plc):
            ticket = self._decide(approval_id)
        self.assertEqual(ticket["status"], "rolled_back", ticket["decision_note"])
        tx = self.runtime.wal_store.get_transaction(ticket["tx_id"])
        self.assertEqual(tuple(step.adapter for step in tx.steps), ("schedule", "execution", "control"))
        self.assertEqual(tuple(step.status for step in tx.steps), ("rolled_back",) * 3)
        self.assertEqual(tx.steps[-1].error, error)
        for step in tx.steps[:2]:
            self.assertEqual(step.receipt.before_versions, versions[step.adapter])
            self.assertEqual(step.receipt.after_versions, during[step.adapter])
            self.assertNotEqual(during[step.adapter], versions[step.adapter])
        self._assert_restored(order, before, versions, during)


if __name__ == "__main__":
    unittest.main()
