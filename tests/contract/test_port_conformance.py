"""Reusable write-port contract. Each binding supplies two rows and a fault injector."""

from dataclasses import replace
from unittest import TestCase

from iuos.adapters import HttpResponse, OptimisticLockError, ReadBackMismatchError
from iuos.domain import ExecutionRecord, ScheduleAllocation
from tests.fakes.industrial import FakeExecutionPort, FakeSchedulePort
from tests.unit import test_adapters as wire


class BatchContract:
    def setUp(self):
        self.bind()
        self.read = self.port.read_allocations if self.schedule else self.port.read_executions
        self.write = self.port.write_allocations if self.schedule else self.port.write_executions
        self.initial = self.read(["A"])
        self.before = self.port.read_versions(["A"])

    def test_health_and_precise_scope(self):
        self.assertTrue(self.port.health().ready)
        self.assertEqual(self.read(["outside"]), ())
        count = self.requests()
        self.assertEqual(self.read([]), ())
        self.assertEqual(self.port.read_versions([]), {})
        self.assertEqual(self.port.read_snapshot([]), ((), {}))
        self.assertEqual(self.requests(), count)
        self.offline()
        self.assertFalse(self.port.health().ready)

    def test_stale_version_never_mutates(self):
        count = self.mutations()
        with self.assertRaises(OptimisticLockError):
            self.write(self.desired, {"A": "stale"})
        self.assertEqual(self.mutations(), count)
        self.assertEqual(self.read(["A"]), self.initial)

    def test_batch_version_and_idempotent_compensation(self):
        self.assertEqual(self.port.read_versions(["A"]), self.before)
        receipt = self.write(self.desired, self.before)
        rows, versions = self.port.read_snapshot(["A"])
        self.assertCountEqual(rows, self.desired)
        self.assertNotEqual(self.before, versions)
        self.assertEqual(versions, receipt.after_versions)
        self.assertEqual(versions, self.port.read_versions(["A"]))
        self.port.compensate(receipt)
        self.port.compensate(receipt)
        self.assertCountEqual(self.read(["A"]), self.initial)

    def test_readback_mismatch_restores_written_prefix(self):
        self.break_second()
        with self.assertRaises(ReadBackMismatchError):
            self.write(self.desired, self.before)
        self.assertCountEqual(self.read(["A"]), self.initial)

    def test_external_edit_requires_review(self):
        receipt = self.write(self.desired, self.before)
        self.external_edit()
        changed = self.read(["A"])
        self.assertNotEqual(self.port.read_versions(["A"]), receipt.after_versions)
        with self.assertRaises(OptimisticLockError):
            self.port.compensate(receipt)
        preview = self.port.recovery_preview(receipt)
        self.assertTrue(preview)
        self.assertIn("revision", next(iter(preview.values())))
        self.assertTrue(all(set(row) >= {"current", "restore"} for row in preview.values()))
        self.port.compensate(receipt, reviewed=preview)
        self.assertNotEqual(changed, self.read(["A"]))
        self.assertCountEqual(self.read(["A"]), self.initial)


def allocations():
    return tuple(ScheduleAllocation(key, "A", key, ("M1",), "2026-11-30T09:00:00+00:00",
                                    "2026-11-30T09:18:00+00:00", 60, 78) for key in ("P1", "P2"))


def cards():
    return tuple(ExecutionRecord(key, "A", key, "scheduled", resource_id="old", process_version="v1")
                 for key in ("J1", "J2"))


class FakeBinding:
    def bind(self):
        self.port = FakeSchedulePort(()) if self.schedule else FakeExecutionPort(cards())
        self.desired = allocations() if self.schedule else tuple(replace(c, resource_id="M1") for c in cards())

    def requests(self):
        return len(self.port.events)

    def mutations(self):
        return sum(event.endswith(".write") for event in self.port.events)

    def offline(self):
        self.port.online = False

    def external_edit(self):
        key = next(reversed(self.port.records))
        row = self.port.records[key]
        self.port.records[key] = (replace(row, resource_ids=("external",)) if self.schedule
                                  else replace(row, resource_id="external"))

    def break_second(self):
        self.port.mismatch_readback = True


class FakeSchedule(FakeBinding, BatchContract, TestCase):
    schedule = True


class FakeExecution(FakeBinding, BatchContract, TestCase):
    schedule = False


class HttpBinding:
    def requests(self):
        return len(self.http.calls)

    def mutations(self):
        return sum(method != "GET" for method, *_ in self.http.calls)

    def offline(self):
        self.http.routes["GET", self.health_path] = HttpResponse(503, b"", {})


class FreppleHttp(HttpBinding, BatchContract, TestCase):
    schedule = True

    def bind(self):
        fixture = wire.FreppleTests()
        fixture.setUp()
        self.port, self.http, self.rows = fixture.aps, fixture.http, fixture.rows
        self.health_path = wire.APS + "resource/"
        self.desired = allocations()
        self.http.routes["GET", wire.PLAN + "P2/"] = lambda *_: self.rows.get("P2", HttpResponse(404, b"", {}))
        self.http.routes["DELETE", wire.PLAN + "P2/"] = lambda *_: self.rows.pop("P2")
        self.normal = fixture._put

    def external_edit(self):
        self.rows["P2"].update(resources=[{"resource": "external"}], lastmodified="outside")

    def break_second(self):
        def bad(query, body):
            row = body[0]
            return self.normal(query, dict(row, resources=[]) if row["reference"] == "P2" else row)
        self.http.routes["POST", wire.PLAN] = bad


class JobCardHttp(HttpBinding, BatchContract, TestCase):
    schedule = False

    def bind(self):
        self.port, self.http, first = wire.ErpTests()._mes()
        self.health_path = wire.PING
        first.update(operation="J1")
        self.second = dict(first, name="J2", operation="J2")
        self.http.routes["GET", wire.CARDS] = {"data": [first, self.second]}
        self.http.routes["GET", wire.CARDS + "/J2"] = {"data": self.second}

        def save(_, body):
            self.second.update(body, modified=body["modified"] + "1")
            return {"data": self.second}

        self.http.routes["PUT", wire.CARDS + "/J2"] = save
        self.desired = tuple(replace(c, resource_id="M1") for c in cards())

    def break_second(self):
        self.http.routes["PUT", wire.CARDS + "/J2"] = lambda _, body: {"data": dict(self.second, **body)}

    def external_edit(self):
        self.second.update(workstation="external", modified="outside")
