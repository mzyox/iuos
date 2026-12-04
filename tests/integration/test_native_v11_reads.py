"""Exercise v1.1 GETs against native adapters in the isolated two-plant fixture."""
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase, skipUnless

from iuos.adapters.southbound_client import PlaneB
from iuos.adapters.southbound_graph import graph_from_cut
from iuos.app.config import load_config
from southbound_bridge.server import create_server
from southbound_kit.mock_receiver.validation import ValidationError, validate_wire
from southbound_kit.mock_receiver.wire import digest
from tests.integration import test_native_southbound_conformance as native


@skipUnless(os.getenv("IUOS_RUN_V11_READS") == "1", "requires dedicated native validation stack")
class NativeV11Reads(TestCase):
    def exercise(self, path, plant, model, seed):
        driver = native.NativeSouthboundConformance()
        driver.connect(path, plant)
        before = driver.evidence()
        self.addCleanup(lambda: self.assertEqual(driver.evidence(), before))
        with ExitStack() as stack:
            fixture = TestCase()
            fixture.erp, fixture.aps = driver.erp, driver.aps
            fixture.credentials, fixture.plant = driver.credentials, plant
            fixture.addCleanup = stack.callback
            config = native.native_profile(load_config(path), stack)
            south = dict(config.raw_config["southbound"])
            south.pop("dispatch_key_env", None)
            config = replace(config, raw_config={**config.raw_config, "southbound": south})
            order = seed(fixture)
            if model == "discrete_job_shop":
                config, _ = native.stock_fixture.multiwarehouse(fixture, config, order)
            else:
                config = stack.enter_context(native.automotive_scada(driver, config))
            scratch = stack.enter_context(TemporaryDirectory(dir=native.ROOT / ".tmp"))
            server = stack.enter_context(create_server(config, ledger_path=Path(scratch)/"bridge.db",
                                                      environment_mode="validation"))
            self.assertIsNone(server.bridge.workstation_dispatch)
            self.assertIsNone(server.bridge.test_order_id)
            thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            stack.callback(thread.join, 5)
            stack.callback(server.shutdown)
            client = PlaneB(dict(adapter_url=server.bridge.callback_url, protocol_version="1.1", timeout_seconds=180),
                            plant, model, config.max_spindle_temp_c, 10)
            report = self.observe(client, order)
        after = driver.evidence()
        self.assertEqual(before, after)
        report.update(before_native_sha256=before, restored_native_sha256=after)
        output = native.ROOT / ".tmp" / f"P.1_{plant}_native.json"
        output.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"{plant} v1.1 read passed, {len(before)} baseline checks restored", flush=True)

    def observe(self, client, order):
        health = client.description()
        self.assertEqual((health["environment_mode"], health["data_origin"]), ("validation", "native"))
        self.assertTrue(all(r["ready"] for r in health["domains"].values() if r.get("available", True)))
        self.assertFalse(any(row["write"] or row["compensate"] for row in health["target_capabilities"]))
        cut = client.snapshot()
        self.assertEqual(cut["protocol_version"], "1.1")
        self.assertEqual(cut["snapshot_id"], digest({k: v for k, v in cut.items() if k != "snapshot_id"}))
        self.assertNotIn("conformance", cut)
        self.assertFalse(cut.get("pending_transactions"))
        with self.assertRaises(ValidationError) as err:
            validate_wire("1.1", "snapshot", {**cut, "plant": {**cut["plant"], "undeclared_probe": True}})
        self.assertEqual(err.exception.path, "$.plant.undeclared_probe")
        graph = graph_from_cut(cut, client.limit, client.stale_seconds)
        self.assertIn(order, graph.orders)
        self.assertTrue(graph.resources and graph.processes)
        self.assertEqual(graph.capture_id, cut["snapshot_id"])
        self.assertEqual(graph.source_constraints_digest, graph.normalized_constraints_digest)
        self.assertEqual(graph.version_tokens, cut["revisions"])
        return dict(taskbook="v3.2", protocol="1.1", plant_namespace=client.plant, source_id=client.source_id,
                    planning_model=client.model, as_of=cut["as_of"], snapshot_id=graph.capture_id,
                    health_sha256=digest(health), revision_sha256=digest(cut["revisions"]),
                    graph_digest=graph.source_constraints_digest, orders=len(graph.orders), resources=len(graph.resources),
                    level="L1", target_writes_tested=False)

    def test_automotive(self):
        self.exercise(native.ROOT / "iuos.toml", "plant.default.automotive", "flow_sequence", native.automotive_order)

    def test_discrete(self):
        self.exercise(native.OT, "plant.default.discrete", "discrete_job_shop", native.discrete_order)
