"""Public v1 examples and invariants checked by the standalone standard-library validator."""

from copy import deepcopy
import json
from pathlib import Path
from unittest import TestCase

from southbound_kit.mock_receiver.topology import validate_topology
from southbound_kit.mock_receiver.validation import ValidationError, validate


KIT = Path(__file__).resolve().parents[2] / "southbound_kit"


def example(name):
    return json.loads((KIT / "examples" / f"{name}.json").read_text(encoding="utf-8"))


def change(payload, keys, value):
    target = payload
    for key in keys[:-1]:
        target = target[key]
    target[keys[-1]] = value


class SouthboundSchema(TestCase):
    def invalid(self, check, data, path):
        with self.assertRaises(ValidationError) as ctx:
            check(data)
        self.assertEqual(ctx.exception.path, path)
        self.assertRegex(ctx.exception.message, "[一-龥]")

    def test_all_examples_and_machine_route_definitions(self):
        schema = json.loads((KIT / "schemas/protocol_v1.json").read_text(encoding="utf-8"))
        for endpoint, names in schema["x-routes"].items():
            for name in filter(None, names):
                self.assertIn(name, schema["$defs"], endpoint)
        for name in ("automotive", "assembly"):
            view = example(name)
            validate("snapshot", view)
            validate_topology(view)
        for name, push in example("push").items():
            validate(name, push)

    def test_clock_rejects_missing_offset_fraction_bad_calendar_and_missing_fields(self):
        msg = example("push")["telemetry"]
        for clock in ("08:00:00", "2026-12-03T08:00:00", "2026-12-03T08:00:00.0Z",
                      "2026-02-29T08:00:00+08:00", "2026-12-03T08:00:00+08:60"):
            with self.subTest(clock=clock):
                msg["samples"][0]["observed_at"] = clock
                self.invalid(lambda data: validate("telemetry", data), msg, "$.samples[0].observed_at")
        msg["samples"][0]["observed_at"] = "2024-02-29T08:00:00Z"
        validate("telemetry", msg)
        del msg["samples"][0]["observed_at"]
        self.invalid(lambda data: validate("telemetry", data), msg, "$.samples[0].observed_at")

    def test_station_location_and_namespace_are_required(self):
        msg = example("push")["station_event"]
        for kind in ("operation_start", "operation_complete"):
            candidate = {**msg, "kind": kind, "resource_id": "weld"}
            self.invalid(lambda x: validate("station_event", x), candidate, "$.buffer_id")
            del candidate["buffer_id"]
            validate("station_event", candidate)
            del candidate["resource_id"]
            self.invalid(lambda x: validate("station_event", x), candidate, "$.resource_id")
        for kind in ("buffer_enter", "buffer_exit"):
            validate("station_event", {**msg, "kind": kind})
        del msg["plant_namespace"]
        self.invalid(lambda x: validate("station_event", x), msg, "$.plant_namespace")

    def test_bad_callback_addresses_rejected_with_path(self):
        packet = example("push")["register"]
        for address in ("http://u:p@localhost", "ftp://localhost", "http://localhost:0", "http://x/path?a=b"):
            packet["callback_base_url"] = address
            self.invalid(lambda x: validate("register", x), packet, "$.callback_base_url")

    def test_durations_counts_finite_numbers_and_raw_identifier_maps(self):
        mutations = (
            (("resources", 0, "layout", "stage_order"), -1, "$.resources[0].layout.stage_order"),
            (("buffers", 0, "min_lag_s"), 2.5, "$.buffers[0].min_lag_s"),
            (("plant", "horizon_s"), True, "$.plant.horizon_s"),
            (("units", 0, "options"), ["x", "x"], "$.units[0].options[1]"),
            (("orders", 0, "quantity"), False, "$.orders[0].quantity"),
            (("telemetry", 0, "metrics", "power_kw"), float("inf"), "$.telemetry[0].metrics.power_kw"),
            (("orders", 0, "due_s"), 1, "$.orders[0].due_at"),
        )
        for keys, value, path in mutations:
            with self.subTest(path=path):
                data = example("automotive")
                change(data, keys, value)
                self.invalid(lambda x: validate("snapshot", x), data, path)
        validate("revisions_response", {"revisions": {"schedule:floor_at": "opaque", "control:cycle_s": "v"}})
        self.invalid(lambda x: validate("revisions_response", x),
                     {"revisions": {"unscoped": "v"}}, "$.revisions.unscoped")

    def test_dangling_references_and_buffer_capacity(self):
        mutations = (
            (("resources", 0, "layout", "downstream_ids", 0), "gone", "$.resources[0].layout.downstream_ids[0]"),
            (("buffers", 0, "occupants", 0), "gone", "$.buffers[0].occupants[0]"),
            (("buffers", 0, "initial_occupancy"), 2, "$.buffers[0].initial_occupancy"),
            (("buffers", 0, "capacity"), 0, "$.buffers[0].occupants"),
            (("orders", 0, "order_id"), "new", "$.units[0].order_id"),
            (("units", 0, "route", 0), "gone", "$.units[0].route[0]"),
            (("processes", "operations", 1, "predecessor_ids", 0), "gone",
             "$.processes.operations[1].predecessor_ids[0]"),
            (("materials", "requirements", 0, "operation_id"), "gone", "$.materials.requirements[0].operation_id"),
            (("telemetry", 0, "resource_id"), "gone", "$.telemetry[0].resource_id"),
            (("materials", "requirements", 0, "order_id"), "gone", "$.materials.requirements[0].order_id"),
        )
        for keys, value, path in mutations:
            with self.subTest(path=path):
                view = example("automotive")
                change(view, keys, value)
                self.invalid(validate_topology, view, path)

    def test_process_cycle_and_reciprocal_layout(self):
        view = example("assembly")
        view["processes"]["operations"][0]["predecessor_ids"] = ["join"]
        with self.assertRaisesRegex(ValidationError, "环路"):
            validate_topology(view)
        view = example("assembly")
        view["resources"][2]["layout"]["upstream_ids"].remove("C1")
        self.invalid(validate_topology, view, "$.resources[1].layout.downstream_ids[0]")

    def test_opening_and_current_occupancy_can_differ_after_mes_event(self):
        view = example("automotive")
        view["buffers"][0].update(opening_occupants=["VIN-01"], occupants=[], occupancy=0)
        view["buffers"][1].update(opening_occupants=[], occupants=["VIN-01"], occupancy=1)
        opening, current = (b["lanes"][0] for b in view["buffers"])
        current["units"] = [opening["units"].pop()]
        view["units"][0]["current_position"]["ref_id"] = "PBS"
        event = example("push")["station_event"]
        view["buffer_events"] = [{**event, "kind": "buffer_exit"}]
        validate("snapshot", view)
        validate_topology(view)
        view["buffers"][1]["occupancy"] = 0
        self.invalid(validate_topology, view, "$.buffers[1].occupancy")
        view["buffers"][1]["occupancy"] = 1
        view["buffer_events"][0]["buffer_id"] = "missing"
        self.invalid(validate_topology, view, "$.buffer_events[0].buffer_id")

    def test_write_contracts_target_specific_readback_and_review(self):
        view = example("assembly")
        row = view["conformance"]["schedule"]
        common = dict(snapshot_id=view["snapshot_id"], idempotency_key="i", expected_revisions={"schedule:ORDER-B": "v"})
        scheduled = dict(**common, target="schedule", payload={"allocations": [row]})
        validate("commit", scheduled)
        bad = deepcopy(scheduled)
        bad["payload"]["allocations"][0]["ends_at"] = row["starts_at"]
        self.invalid(lambda x: validate("commit", x), bad, "$.payload.allocations[0].ends_at")
        for target, ideal in (("execution", "executions"), ("control", "resource_ids")):
            self.invalid(lambda x: validate("commit", x), {**common, "target": target, "payload": {}},
                         "$.payload." + ideal)
        receipt = dict(receipt_id="r", target="schedule", before_revisions={"schedule:ORDER-B": "v"},
                       after_revisions={"schedule:ORDER-B": "w"}, compensation_token="opaque", replayed=False)
        validate("compensation", dict(target="schedule", receipt=receipt, idempotency_key="undo",
                                      reviewed={"native_pk": {"source_updated_at": "native representation"}}))
        self.invalid(lambda x: validate("revisions_request", x), {"bypass_cache": 1}, "$.bypass_cache")
