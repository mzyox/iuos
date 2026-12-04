"""Exercise the frozen endpoint and the opt-in B-plane contract without the kernel."""

from hashlib import sha256
from itertools import product
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from zipfile import ZipFile

from scripts import export_southbound_kit as kit
from southbound_kit.mock_receiver import validation as wire


def example(name):
    return json.loads((kit.KIT / "examples" / (name + ".json")).read_text(encoding="utf-8"))


def health():
    registration = example("push")["register"]
    row = {k: registration[k] for k in ("plant_namespace", "environment_mode", "declared_capabilities")}
    domains = "order process inventory schedule execution telemetry control".split()
    row.update(protocol_version="1.1", schema_version="1.1", planning_models=["hybrid_plant"],
               domains={k: {"ready": True} for k in domains},
               target_capabilities=[dict(target=name, read=True, write=True, readback=True, compensate=True,
                                         ready=name == "inventory_reservation")
                                    for name in ("inventory_reservation", "assembly_binding")])
    return row


class ProtocolCompatibility(TestCase):
    def test_native_sample_freshness_interval_must_be_positive(self):
        view = example("v1_1/hybrid")
        for seconds in (1, 0.5, 60):
            view["telemetry"][0]["poll_stale_seconds"] = seconds
            wire.validate_wire("1.1", "snapshot", view)
        for invalid in (False, 0, -1, "1"):
            view["telemetry"][0]["poll_stale_seconds"] = invalid
            with self.assertRaises(wire.ValidationError) as error:
                wire.validate_wire("1.1", "snapshot", view)
            self.assertEqual(error.exception.path, "$.telemetry[0].poll_stale_seconds")

    def test_frozen_v1(self):
        for name, expected in (
            ("PROTOCOL_V1.md", "adef515fdd97da44c450e542f76d911871b404b54cbb92f9e8301ac37ba0ffa8"),
            ("schemas/protocol_v1.json", "0b73a213bdabab2e481ec5fc0437520cc9f7d847496eac92c121c968c8c21483"),
        ):
            self.assertEqual(sha256((kit.KIT / name).read_bytes()).hexdigest(), expected)

    def test_pairings_dispatch_compatible_documents_and_refuse_lossy_fallback(self):
        for client, server in product(("1.0", "1.1"), repeat=2):
            with self.subTest(client=client, server=server):
                version = wire.negotiate(client, server, "flow_sequence")
                self.assertEqual(version, min(client, server))
                ordinary = example("automotive")
                ordinary.update(protocol_version=version, schema_version=version)
                wire.validate_wire(version, "snapshot", ordinary)
                hybrid = example("v1_1/hybrid")
                if version == "1.1":
                    self.assertEqual(wire.negotiate(client, server, "hybrid_plant"), version)
                    wire.validate_wire(version, "snapshot", hybrid)
                else:
                    with self.assertRaises(wire.ValidationError):
                        wire.negotiate(client, server, "hybrid_plant")
                    with self.assertRaises(wire.ValidationError):
                        wire.negotiate(client, server, "flow_sequence", requires_v1_1=True)
                    with self.assertRaises(wire.ValidationError):
                        wire.validate("snapshot", hybrid)
                    ordinary["topology"] = hybrid["topology"]
                    with self.assertRaises(wire.ValidationError):
                        wire.validate_wire(version, "snapshot", ordinary, strict_unknown_fields=False)

    def test_partial_readiness_never_transfers_between_plants_or_targets(self):
        b = health()
        plant = b["plant_namespace"]
        required = ["inventory_reservation"]
        self.assertTrue(wire.ready_for(b, plant, required))
        self.assertFalse(wire.ready_for(b, "other", required))
        self.assertFalse(wire.ready_for(b, plant, required + ["assembly_binding"]))
        self.assertFalse(wire.ready_for(b, plant, ["control"]))
        self.assertFalse(wire.ready_for(b, plant, []))
        for field in ("read", "write", "compensate", "readback", "ready"):
            bad = health()
            bad["target_capabilities"][0][field] = False
            self.assertFalse(wire.ready_for(bad, plant, required))
        b["target_capabilities"].append(b["target_capabilities"][0])
        with self.assertRaises(wire.ValidationError):
            wire.ready_for(b, plant, required)

    def test_strict_nested_extensions_version_and_conservation(self):
        for key in ("injected", "input_quantity"):
            doc = example("v1_1/hybrid")
            doc["topology"]["handoffs"][0][key] = 2
            with self.assertRaisesRegex(wire.ValidationError, key):
                wire.validate_wire("1.1", "snapshot", doc)
        doc = example("v1_1/hybrid")
        doc.pop("topology")
        with self.assertRaisesRegex(wire.ValidationError, "topology"):
            wire.validate_wire("1.1", "snapshot", doc)
        for version in ("1.0", "1.2"):
            with self.assertRaises(wire.ValidationError):
                wire.validate_wire(version, "health", health())

    def test_both_kits_are_deterministic_and_standalone(self):
        env = dict(os.environ, PYTHONPATH="", PYTHONNOUSERSITE="1")
        env.pop("PYTHONHOME", None)
        for version in ("1.0", "1.1"):
            archive = kit.export(version)
            self.assertEqual(archive.read_bytes(), kit.export(version).read_bytes())
            with TemporaryDirectory() as cwd, ZipFile(archive) as bundle:
                self.assertIsNone(bundle.testzip())
                self.assertEqual("schemas/protocol_v1_1.json" in bundle.namelist(), version == "1.1")
                self.assertEqual("examples/v1_1/hybrid.json" in bundle.namelist(), version == "1.1")
                bundle.extractall(cwd)
                args = [sys.executable, "-S", "-B", "-m", "mock_receiver.protocol", version, "snapshot"]
                for name in ("automotive", "v1_1/hybrid"):
                    path = Path(cwd) / "examples" / (name + ".json")
                    if not path.exists():
                        self.assertEqual((version, name), ("1.0", "v1_1/hybrid"))
                        path = Path(cwd) / "inbound.json"
                        path.write_text(json.dumps(example(name)), encoding="utf-8")
                    result = subprocess.run([*args, str(path)], cwd=cwd, env=env, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode == 0, (version == "1.1") == ("hybrid" in name),
                                     result.stderr)
                if version == "1.1":
                    for target in ("inventory_reservation", "assembly_binding"):
                        result = subprocess.run([*args[:-1], "commit", f"examples/v1_1/{target}.json"],
                                                cwd=cwd, env=env, capture_output=True, timeout=10)
                        self.assertEqual(result.returncode, 0, result.stderr)

    def test_source_id_and_target_capability_shape(self):
        b = health()
        b["source_id"] = "warehouse-1"
        wire.validate_wire("1.1", "snapshot", {**example("v1_1/hybrid"), "source_id": b["source_id"]})
        wire.validate_wire("1.1", "health", b)
        b["target_capabilities"][0]["ready"] = 1
        with self.assertRaisesRegex(wire.ValidationError, "ready"):
            wire.validate_wire("1.1", "health", b)

    def test_prerequisites_have_closed_payloads_scoped_receipts_and_independent_readback(self):
        snapshot = example("v1_1/hybrid")
        for target in ("inventory_reservation", "assembly_binding"):
            doc = example("v1_1/" + target)
            wire.validate_wire("1.1", "commit", doc)
            with self.assertRaises(wire.ValidationError):
                wire.validate("commit", doc)
            for change in (dict(quantity=True), dict(quantity=1.5), dict(rogue=True)):
                with self.assertRaises(wire.ValidationError):
                    wire.validate_wire("1.1", "commit", {**doc, "payload": {**doc["payload"], **change}})
            for revisions in ({}, {"order:ORDER-A": "1"}):
                with self.assertRaises(wire.ValidationError):
                    wire.validate_wire("1.1", "commit", {**doc, "expected_revisions": revisions})
            common = dict(plant_namespace=doc["plant_namespace"], target=target)
            before = doc["expected_revisions"]
            receipt = dict(**common, receipt_id="r", before_revisions=before,
                           after_revisions={k: "10" for k in before}, compensation_token="test", replayed=False)
            undo = dict(**common, idempotency_key="reverse", receipt=receipt)
            wire.validate_wire("1.1", "receipt", receipt)
            wire.validate_wire("1.1", "compensation", undo)
            wire.validate_wire("1.1", "compensated", dict(**common, receipt_id="r", restored=True, replayed=False))
            with self.assertRaisesRegex(wire.ValidationError, "plant_namespace"):
                wire.validate_wire("1.1", "compensation", {**undo, "plant_namespace": "other"})
            fact = dict(value=doc["payload"], revision="10")
            if target == "inventory_reservation":
                fact.update(reservation_id="sre", remaining_quantity=1)
            else:
                fact.update(actual_locked=False)
            snapshot[target + "s"] = [fact]
        wire.validate_wire("1.1", "snapshot", snapshot)
        snapshot["inventory_reservations"][0]["remaining_quantity"] = 2
        with self.assertRaisesRegex(wire.ValidationError, "remaining_quantity"):
            wire.validate_wire("1.1", "snapshot", snapshot)

    def test_hybrid_identity_and_capacity_faults(self):
        for mutate in (
            lambda s: s["topology"]["slots"].pop(),
            lambda s: s["topology"]["segments"][0]["operation_instance_ids"].pop(),
            lambda s: s["topology"]["handoffs"].pop(),
            lambda s: s["topology"]["handoffs"][1].update(lot_id="L1"),
            lambda s: s["schedules"][0].update(visit_index=2),
            lambda s: s["executions"][0].update(slot_id="unknown"),
            lambda s: s["units"][0]["current_position"].update(ref_id="W1"),
        ):
            doc = example("v1_1/hybrid")
            mutate(doc)
            with self.assertRaises(wire.ValidationError):
                wire.validate_wire("1.1", "snapshot", doc)

    def test_both_schemas_have_complete_routes_and_matching_envelopes(self):
        for version in ("1.0", "1.1"):
            suffix = "v1" if version == "1.0" else "v1_1"
            source = kit.KIT / "schemas" / f"protocol_{suffix}.json"
            schema = json.loads(source.read_text(encoding="utf-8"))
            for endpoint, messages in schema["x-routes"].items():
                self.assertIn("/" + suffix.replace("_", ".") + "/", endpoint)
                self.assertTrue(set(filter(None, messages)) <= schema["$defs"].keys())
            for name, payload in example("push").items():
                payload.update(schema_version=version, protocol_version=version)
                wire.validate_wire(version, name, payload)
                payload["schema_version"] = "1.0" if version == "1.1" else "1.1"
                with self.assertRaisesRegex(wire.ValidationError, "schema_version"):
                    wire.validate_wire(version, name, payload)

    def test_old_endpoint_rejects_slot_extensions_even_in_permissive_mode(self):
        event = {**example("push")["station_event"], "segment_id": "extra"}
        with self.assertRaisesRegex(wire.ValidationError, "segment_id"):
            wire.validate("station_event", event)
        doc = example("v1_1/hybrid")
        commit = dict(target="schedule", expected_revisions=doc["revisions"], snapshot_id=doc["snapshot_id"],
                      idempotency_key="test", payload=dict(allocations=doc["schedules"]))
        with self.assertRaises(wire.ValidationError):
            wire.validate("commit", commit)

    def test_flow_projection_preserves_position_basis_and_event_origin(self):
        doc = example("automotive")
        doc.update(protocol_version="1.1", schema_version="1.1")
        doc["units"][0]["position_basis"] = "logical_projection"
        doc["resources"][0].update(initial_setup="", max_run=2, unavailable_windows=[["08:00", "08:30"]])
        doc["buffers"][0].update(intake_window_s=90, intake_limit=2)
        event = example("push")["station_event"]
        event.update(protocol_version="1.1", schema_version="1.1", source_event_id="upstream",
                     evidence_kind="logical_projection")
        doc["buffer_events"] = [event]
        doc["executions"] = [dict(execution_id="run", order_id="ORDER-A", operation_id="weld",
                                  state="running", completed_quantity=0, process_version="r1")]
        wire.validate_wire("1.1", "snapshot", doc)
        event["evidence_kind"] = "invalid"
        with self.assertRaisesRegex(wire.ValidationError, "evidence_kind"):
            wire.validate_wire("1.1", "snapshot", doc)
