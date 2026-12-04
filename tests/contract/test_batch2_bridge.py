"""Pair the real HTTP handler and adapter, with isolated native port doubles."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from iuos.adapters.planning import planning_model
from iuos.adapters.southbound_client import PlaneB, SouthboundError
from iuos.adapters.southbound_graph import graph_from_cut
from iuos.domain.execution_capability import ExecutionWitness
from tests.fakes.southbound_ports import BridgeFixture


def client(url, version="1.1", model="discrete_job_shop"):
    return PlaneB(dict(adapter_url=url, protocol_version=version), "plant.example.bridge", model, 78, 10)


class ReadBridge(TestCase):
    def test_large_refused_body_preserves_the_structured_response(self):
        with TemporaryDirectory() as tmp, BridgeFixture().serve(Path(tmp) / "bridge.db") as service:
            peer = client(service.callback_url)
            for size in (1, 131072, 524288):
                with self.subTest(size=size), self.assertRaises(SouthboundError) as err:
                    peer._http("commits", {"target": "execution", "body": "x" * size})
                self.assertEqual(err.exception.status, 403)
                self.assertEqual(err.exception.code, "UNSUPPORTED_CAPABILITY")

    def test_hybrid_http_partial_capability_never_inherits_the_other_target(self):
        path = Path(__file__).resolve().parents[2] / "southbound_kit/examples/v1_1/hybrid.json"
        view = json.loads(path.read_text(encoding="utf-8"))
        plant = view["plant_namespace"]
        with TemporaryDirectory() as tmp, BridgeFixture().serve(Path(tmp) / "bridge.db") as service:
            health = client(service.callback_url).description()
            health.update(plant_namespace=plant, planning_models=["hybrid_plant"])
            targets = ("inventory_reservation", "assembly_binding")
            health["target_capabilities"] = [
                dict(target=t, read=True, write=True, compensate=True, readback=True, ready=t == targets[0])
                for t in targets]
            local = [ExecutionWitness("1.1", plant, t, plant, "commit-" + t, "read-" + t, "undo-" + t)
                     for t in targets]
            peer = PlaneB(dict(adapter_url=service.callback_url, protocol_version="1.1"), plant,
                          "hybrid_plant", 78, 10)
            def projection(_, method, parts):
                return health if parts.path.endswith("/health") else view
            with patch("southbound_bridge.server.read_v11", side_effect=projection):
                graph = graph_from_cut(peer.snapshot(), 78, 10)
                self.assertEqual(graph.planning_model, "hybrid_plant")
                self.assertFalse(peer.execution_capabilities().can_execute(targets[:1]))
                matrix = peer.execution_capabilities(local)
                self.assertTrue(matrix.can_execute(targets[:1]))
                self.assertFalse(matrix.can_execute(targets))
                self.assertFalse(matrix.can_execute(targets[1:]))

    def test_both_routes_read_same_revisions_without_minting_write_rights(self):
        with TemporaryDirectory() as tmp, BridgeFixture().serve(Path(tmp) / "bridge.db") as service:
            old, new = client(service.callback_url, "1.0"), client(service.callback_url)
            a, b = old.snapshot(), new.snapshot()
            self.assertEqual((a["protocol_version"], b["protocol_version"]), ("1.0", "1.1"))
            self.assertEqual(a["revisions"], b["revisions"])
            self.assertNotEqual(a["snapshot_id"], b["snapshot_id"])
            self.assertNotIn("conformance", b)
            self.assertFalse(any(row.write for row in new.execution_capabilities().targets.values()))
            with new.authorized("trial", None), self.assertRaises(PermissionError):
                new.authorized_call("commit", {})
            with self.assertRaises(SouthboundError) as err:
                new._http("commits", {"target": "execution"})
            self.assertEqual(err.exception.status, 403)
            with self.assertRaises(ValueError):
                client(service.callback_url, model="hybrid_plant").snapshot()

    def test_mismatched_routes_and_lossy_hybrid_are_rejected(self):
        for url, version in (("http://localhost/api/adapter/v1", "1.1"),
                             ("http://localhost/api/adapter/v1.1", "1.0"), ("http://localhost", "1.2")):
            with self.assertRaises(ValueError):
                client(url, version)
        settings = dict(planning_model="hybrid_plant")
        with self.assertRaises(ValueError):
            planning_model(settings, {"southbound": {"adapter_url": "http://localhost"}})
        raw = {"southbound": dict(adapter_url="http://localhost", protocol_version="1.1")}
        self.assertEqual(planning_model(settings, raw), "hybrid_plant")
        with self.assertRaises(ValueError):
            client("http://localhost", "1.0", "hybrid_plant")

    def test_unavailable_version_falls_back_only_for_legacy_reads(self):
        with TemporaryDirectory() as tmp, BridgeFixture().serve(Path(tmp) / "bridge.db") as service:
            with patch("southbound_bridge.server.read_v11", side_effect=LookupError("v1 only")):
                new = client(service.callback_url)
                self.assertEqual(new.snapshot()["protocol_version"], "1.0")
                with self.assertRaises(ValueError):
                    new.execution_capabilities()
                with self.assertRaises(ValueError):
                    client(service.callback_url, model="hybrid_plant").snapshot()
