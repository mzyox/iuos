"""Domain canon and resource invariants."""

from dataclasses import FrozenInstanceError, dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from hashlib import sha256
import unittest

from iuos.domain import (
    OperationalState, Resource6RNode, ResourceDimension, SemanticGraph,
    canonical_json, sha256_hex, utc_now_iso,
)


class Stage(Enum):
    READY = "ready"


@dataclass(frozen=True)
class CanonicalRecord:
    stage: Stage
    labels: frozenset[str]


class CanonicalTests(unittest.TestCase):
    def test_canonicalizes_dataclasses_enums_sets_and_nested_mappings(self):
        record = CanonicalRecord(Stage.READY, frozenset(("é", "a")))
        first = {"z": {"y": {"c", "b"}, "x": OperationalState.IDLE}, "a": record}
        second = {"a": {"stage": "ready", "labels": ["a", "é"]}, "z": {"x": "idle", "y": ["b", "c"]}}
        expected = '{"a":{"labels":["a","é"],"stage":"ready"},"z":{"x":"idle","y":["b","c"]}}'
        self.assertEqual(canonical_json(first), expected)
        self.assertEqual(canonical_json(second), expected)
        self.assertEqual(sha256_hex(first), sha256(expected.encode("utf-8")).hexdigest())
        self.assertEqual(sha256_hex(first), sha256_hex(second))

    def test_sets_with_mixed_json_values_are_ordered(self):
        self.assertEqual(canonical_json({"a", 1, None}), '["a",1,null]')

    def test_rejects_non_finite_numbers(self):
        with self.assertRaises(ValueError):
            canonical_json({"value": float("nan")})

    def test_timestamp_is_utc(self):
        before = datetime.now(UTC)
        timestamp = datetime.fromisoformat(utc_now_iso())
        self.assertEqual(timestamp.tzinfo, UTC)
        self.assertLessEqual(before, timestamp)
        self.assertLessEqual(timestamp, datetime.now(UTC))


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.resource = Resource6RNode("resource-a", ResourceDimension.EQUIPMENT, "station", {"cut", "measure"})

    def test_matches_role_and_capability_subset(self):
        self.assertTrue(self.resource.matches("station", {"cut"}))
        self.assertTrue(self.resource.matches("station", ()))
        self.assertFalse(self.resource.matches("operator", {"cut"}))
        self.assertFalse(self.resource.matches("station", {"cut", "inspect"}))

    def test_availability_excludes_unhealthy_or_unusable_resources(self):
        for state in OperationalState:
            with self.subTest(state=state):
                node = replace(self.resource, state=state)
                available = state in (OperationalState.IDLE, OperationalState.RUNNING)
                self.assertEqual(node.is_available(), available)
                self.assertEqual(node.matches("station", {"measure"}), available)
        self.assertFalse(replace(self.resource, capacity=0).is_available())

    def test_frozen_records_snapshot_mutable_input(self):
        with self.assertRaises(FrozenInstanceError):
            self.resource.state = OperationalState.RUNNING
        self.assertIsInstance(self.resource.capabilities, frozenset)
        resources = {self.resource.resource_id: self.resource}
        constraints = [{"configuration": {"levels": [1, 2]}}]
        graph = SemanticGraph("plant", resources=resources, constraints=constraints)
        resources.clear()
        constraints[0]["configuration"]["levels"].append(3)
        self.assertEqual(graph.resources[self.resource.resource_id], self.resource)
        self.assertEqual(graph.constraints[0]["configuration"]["levels"], (1, 2))
        with self.assertRaises(FrozenInstanceError):
            graph.plant_namespace = "other"
        with self.assertRaises(TypeError):
            graph.resources[self.resource.resource_id] = None
        self.assertIn('"levels":[1,2]', canonical_json(graph))
