"""Local shift boundaries, APS round trips and telemetry quality."""

from dataclasses import replace
from datetime import UTC, datetime
import json
import unittest
from unittest.mock import patch

from iuos.adapters import AdapterError, FreppleApsAdapter, FuxaScadaAdapter, build_native_adapters
from iuos.domain import OperationalState, ScheduleAllocation, TelemetrySample, canonical_json
from iuos.engine import solve_schedule, sync_semantic_graph, verify_plan
from iuos.engine.graph_sync import is_stale_telemetry, latest_telemetry
from iuos.engine.saga import _change_records
from tests.fakes.industrial import build_fake_bundle
from tests.unit.test_adapters import MemoryHttp, ORIGIN


class PlantTimeTests(unittest.TestCase):
    def setUp(self):
        self.graph = sync_semantic_graph("test", build_fake_bundle())

    def test_shanghai_date_and_shift_precede_utc_date_rollover(self):
        order = replace(self.graph.orders["ORD-A"], due_at="2026-12-02")
        graph = replace(self.graph, synced_at="2026-12-01T23:59:00+00:00", orders={order.order_id: order})
        plan = solve_schedule(graph, [order.order_id], plant_timezone="Asia/Shanghai", approval_lead_seconds=0)
        self.assertTrue(verify_plan(plan, graph).verified)
        self.assertEqual(plan.operations[0].starts_at, "2026-12-02T00:00:00+00:00")
        self.assertEqual(plan.operations[0].start_min, 0)

    def test_aps_day_offsets_follow_23_and_25_hour_plant_days(self):
        for first, next_day in (("2026-03-07T13:00:00+00:00", "2026-03-08T12:10:00+00:00"),
                                ("2026-10-31T12:00:00+00:00", "2026-11-01T13:10:00+00:00")):
            with self.subTest(first=first):
                busy = ScheduleAllocation("old", "earlier", "step", ("M1",), first, next_day)
                order = replace(self.graph.orders["ORD-A"], due_minutes=0)
                graph = replace(self.graph, synced_at=first, orders={order.order_id: order}, schedules={"old": busy})
                plan = solve_schedule(graph, [order.order_id], horizon_min=1600, plant_timezone="America/New_York")
                self.assertTrue(verify_plan(plan, graph).verified)
                allocation = _change_records(plan, graph)[0][0]
                self.assertEqual(allocation.starts_at, next_day)
                self.assertEqual((allocation.start_min, allocation.end_min), (10, 30))
                aps = FreppleApsAdapter(ORIGIN, plant_timezone="America/New_York")
                row = dict(reference=allocation.allocation_id, source=allocation.order_id, operation=allocation.operation_id,
                           startdate=next_day, enddate=allocation.ends_at, resources=[{"resource": "M1"}])
                self.assertEqual(aps._allocation(row), allocation)


class TelemetryQualityTests(unittest.TestCase):
    def test_native_alias_maps_one_physical_machine_for_filtered_reads_and_reservations(self):
        config = {name: {"base_url": ORIGIN} for name in ("erpnext", "frepple", "fuxa", "openplc")}
        config["openplc"].update(modbus_host="localhost", resource_ids=["mill", "erp-mill"])
        config["resource_aliases"] = {"mill": "erp-mill"}
        now = datetime.now(UTC).isoformat()
        project = {"devices": {"plc": {"tags": {"s": {"name": "mill State"}, "t": {"name": "mill Temp"}}}}}
        http = MemoryHttp({("GET", "/api/project"): project, ("GET", "/api/getTagValue"): [
            {"id": "s", "value": 1, "ts": now}, {"id": "t", "value": 845, "ts": now}],
            ("GET", "/api/input/resource/"): [{"name": "mill"}, {"name": "erp-mill"}],
            ("GET", "/api/input/resourceskill/"): [],
            ("GET", "/api/input/manufacturingorder/"): [{"reference": "reserved", "source": "old-order",
                "operation": "process", "resources": [{"resource": "mill"}], "startdate": now, "enddate": now}]})
        adapters = build_native_adapters(config, transport=http)
        sample, = adapters.telemetry.read_telemetry(["erp-mill"])
        self.assertEqual((sample.resource_id, sample.measurements["spindle_temp_c"]), ("erp-mill", 84.5))
        self.assertEqual(adapters.telemetry.read_telemetry(["mill"]), ())
        self.assertEqual([row.resource_id for row in adapters.schedule.read_resources()], ["erp-mill"])
        self.assertEqual(adapters.schedule.read_allocations()[0].resource_ids, ("erp-mill",))
        self.assertEqual(adapters.control.controller_groups(["erp-mill"]), (("erp-mill",),))
        card = dict(name="job", work_order="old-order", operation="process", status="open", workstation="mill")
        with patch.object(adapters.execution, "_cards", return_value={"job": card}):
            self.assertEqual(adapters.execution.read_executions()[0].resource_id, "erp-mill")
        project["devices"]["second"] = {"tags": {"conflicting": {"name": "erp-mill State"}}}
        self.assertTrue(is_stale_telemetry(adapters.telemetry.read_telemetry(["erp-mill"])[0]))
        config["resource_aliases"]["other"] = "erp-mill"
        with self.assertRaises(AdapterError):
            build_native_adapters(config, transport=http)

    def test_instants_and_undated_readings_are_order_independent(self):
        sample = TelemetrySample("lathe", "2026-12-02T08:01:00+08:00", OperationalState.IDLE)
        later = replace(sample, observed_at="2026-12-02T01:01:00Z")
        for newer in (later, replace(sample, observed_at=""), replace(sample, observed_at="bad")):
            for samples in ((sample, newer), (newer, sample)):
                self.assertIs(latest_telemetry(samples)["lathe"], newer)
            self.assertEqual(is_stale_telemetry(newer), newer != later)

    def test_bad_scaled_temperatures_are_isolated_and_json_serializable(self):
        values = {"ok": "350", "word": "offline", "infinite": "Infinity", "nan": "NaN", "bool": True}
        tags = {f"{rid}-{tag}": {"name": f"{rid} {tag}"} for rid in values for tag in ("state", "temp")}
        def read(query, _):
            now = datetime.now(UTC).isoformat()
            return [{"id": key, "value": 1 if key.endswith("-state") else values[key.split("-")[0]], "ts": now}
                    for key in json.loads(query["ids"][0])]
        http = MemoryHttp({("GET", "/api/project"): {"devices": {"plc": {"tags": tags}}},
                           ("GET", "/api/getTagValue"): read})
        samples = latest_telemetry(FuxaScadaAdapter(ORIGIN, transport=http).read_telemetry())
        self.assertEqual(samples["ok"].measurements["spindle_temp_c"], 35)
        for rid in values.keys() - {"ok"}:
            self.assertTrue(is_stale_telemetry(samples[rid]))
            self.assertNotIn("spindle_temp_c", samples[rid].measurements)
        canonical_json(samples)
