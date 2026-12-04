"""Native Job Card time logs, completion submission and optimistic read-back."""

from copy import deepcopy
from dataclasses import replace
from unittest import TestCase

from iuos.adapters import ERPNextMesAdapter, HttpResponse, OptimisticLockError, ReadBackMismatchError
from tests.unit.test_adapters import CARDS, ORDERS, ORIGIN, MemoryHttp


class JobCardProgressTests(TestCase):
    def setUp(self):
        self.card = dict(name="job", work_order="order", operation="cut", workstation="machine", status="Open",
                         docstatus=0, modified="v0", for_quantity=3, time_logs=[], total_completed_qty=0)
        self.updates = []

        def put(_, data):
            self.updates.append(deepcopy(data))
            if self.card["modified"] != data["modified"]:
                return HttpResponse(417, b"stale", {})
            self.card.update(deepcopy(data), modified=f"v{len(self.updates)}")
            if self.card["time_logs"]:
                self.card["total_completed_qty"] = sum(row.get("completed_qty", 0) for row in self.card["time_logs"])
                self.card["status"] = "Completed" if self.card["docstatus"] else "Work In Progress"
            return {"data": self.card}

        self.http = MemoryHttp({("GET", CARDS): lambda *_: {"data": [self.card]},
                                ("GET", CARDS + "/job"): lambda *_: {"data": deepcopy(self.card)},
                                ("PUT", CARDS + "/job"): put})
        self.mes = ERPNextMesAdapter(ORIGIN, transport=self.http)

    def test_open_card_runs_then_submits_native_quantity_and_actuals(self):
        initial, = self.mes.read_executions()
        self.assertEqual(initial.state, "scheduled")
        version = self.mes.read_versions(["order"])
        with self.assertRaises(PermissionError):
            self.mes.transition_execution("job", "start")
        self.assertFalse(self.updates)
        self.card.update(status="Work In Progress", modified="v1", time_logs=[{"from_time": "2026-12-01 00:00:01"}])
        active, = self.mes.read_executions()
        self.assertEqual((active.state, active.actual_starts_at), ("running", "2026-12-01T00:00:01+00:00"))
        self.assertNotEqual(version, self.mes.read_versions(["order"]))
        with self.assertRaises(OptimisticLockError):
            self.mes.write_executions([initial], version)
        self.card["time_logs"][0].update(to_time="2026-12-01 00:07:33", completed_qty=2)
        self.card.update(status="Completed", modified="v2", docstatus=1, total_completed_qty=2, pending_qty=1)
        completed, = self.mes.read_executions()
        self.assertEqual((completed.state, completed.completed_quantity, completed.actual_ends_at),
                         ("completed", 2, "2026-12-01T00:07:33+00:00"))
        self.assertEqual(self.mes.read_executions(), (completed,))
        count = len(self.updates)
        self.mes.write_executions([completed], self.mes.read_versions(["order"]))
        self.assertEqual(len(self.updates), count)
        with self.assertRaisesRegex(ValueError, "已开工"):
            self.mes.write_executions([replace(completed, process_version="new")], self.mes.read_versions(["order"]))
        self.assertEqual(len(self.updates), count)

    def test_external_time_logs_are_visible_and_cancelled_or_held_card_cannot_transition(self):
        self.card.update(status="Work In Progress", time_logs=[{"from_time": "2026-12-02 07:00:00"}])
        record, = self.mes.read_executions()
        self.assertEqual((record.state, record.actual_starts_at), ("running", "2026-12-02T07:00:00+00:00"))
        self.card.update(status="On Hold", is_paused=1)
        with self.assertRaises(PermissionError):
            self.mes.transition_execution("job", "complete")
        self.card.update(docstatus=2)
        self.assertEqual(self.mes.read_executions(), ())
        with self.assertRaises(PermissionError):
            self.mes.transition_execution("job", "start")
        self.assertFalse(self.updates)

    def test_site_local_datetime_round_trips_an_offset_bearing_report(self):
        mes = ERPNextMesAdapter(ORIGIN, transport=self.http, site_timezone="Asia/Shanghai")
        self.card.update(status="Work In Progress", time_logs=[{"from_time": "2026-12-01 08:00:45"}])
        started, = mes.read_executions()
        self.assertEqual(started.actual_starts_at, "2026-12-01T00:00:45+00:00")
        self.card["time_logs"][0].update(to_time="2026-12-01 08:11:35", completed_qty=3)
        self.card.update(status="Completed", docstatus=1, total_completed_qty=3)
        ended, = mes.read_executions()
        self.assertFalse(self.updates)
        self.assertEqual(ended.actual_ends_at, "2026-12-01T00:11:35+00:00")

    def test_managed_plant_reads_only_native_cards_and_controls_plan_fields(self):
        self.http.routes["GET", ORDERS] = {"data": [
            dict(name="order", custom_iuos_plant_namespace="factory", docstatus=1),
            dict(name="other", custom_iuos_plant_namespace="outside", docstatus=1)]}
        self.http.routes["GET", CARDS] = {"data": [self.card, {"name": "outside", "work_order": "other"}]}
        mes = ERPNextMesAdapter(ORIGIN, transport=self.http, plant_namespace="factory", site_timezone="Asia/Shanghai",
                                resource_aliases={"machine": "M1", "alternate": "M2"})
        self.assertEqual(mes.read_executions([]), ())
        self.assertEqual(self.http.calls, [])
        (initial,), versions = mes.read_snapshot(["order"])
        self.assertEqual(initial.resource_id, "M1")
        with self.assertRaises(PermissionError):
            mes.transition_execution("job", "start")
        scheduled = replace(initial, starts_at="2026-12-01T00:00:11+00:00", ends_at="2026-12-01T00:01:26+00:00",
                            resource_id="M2", process_version="r3")
        receipt = mes.write_executions([scheduled], versions)
        self.assertEqual(self.card["workstation"], "alternate")
        self.assertEqual(self.card["scheduled_time_logs"][0]["from_time"], "2026-12-01 08:00:11")
        self.assertEqual(mes.read_executions(), (scheduled,))
        self.assertEqual(self.card["time_logs"], [])
        mes.compensate(receipt)
        mes.compensate(receipt)
        self.assertEqual(mes.read_executions(), (initial,))

    def test_reviewed_compensation_must_not_overwrite_actuals(self):
        initial, = self.mes.read_executions()
        receipt = self.mes.write_executions([replace(initial, resource_id="alternate")], self.mes.read_versions(["order"]))
        self.card.update(time_logs=[dict(from_time="2026-12-01 08:00:03")], status="Work In Progress", modified="v2")
        with self.assertRaises(OptimisticLockError):
            self.mes.compensate(receipt, reviewed=self.mes.recovery_preview(receipt))
        self.assertEqual(self.card["workstation"], "alternate")

    def test_wrong_expected_end_is_detected_even_if_scheduled_logs_are_correct(self):
        initial, = self.mes.read_executions()
        target = replace(initial, starts_at="2026-12-01T00:00:11+00:00", ends_at="2026-12-01T00:01:26+00:00")
        route = self.http.routes["PUT", CARDS + "/job"]

        def put(path, data):
            result = route(path, data)
            if len(self.updates) == 1:
                self.card.update(expected_end_date="2026-12-01 00:01:00")
            return result

        self.http.routes["PUT", CARDS + "/job"] = put
        with self.assertRaises(ReadBackMismatchError):
            self.mes.write_executions([target], self.mes.read_versions(["order"]))
        self.assertEqual(self.mes.read_executions(), (initial,))

    def test_external_edit_between_write_and_readback_is_never_adopted_as_ours(self):
        initial, = self.mes.read_executions()
        route = self.http.routes["PUT", CARDS + "/job"]

        def put(path, data):
            result = deepcopy(route(path, data))
            self.card.update(modified="operator", workstation="other")
            return result

        self.http.routes["PUT", CARDS + "/job"] = put
        with self.assertRaises(OptimisticLockError) as failed:
            self.mes.write_executions([replace(initial, resource_id="M1")], self.mes.read_versions(["order"]))
        self.assertTrue(failed.exception.recovery_required)
        self.assertEqual(self.card["workstation"], "other")
        self.assertEqual(len(self.updates), 1)
