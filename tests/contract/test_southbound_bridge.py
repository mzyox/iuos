"""HTTP contract of the reference bridge with no external system connections."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from iuos.domain import sha256_hex
from southbound_bridge.buffers import update_flow_buffers
from southbound_kit.mock_receiver.runner import run_conformance
from southbound_kit.mock_receiver.server import running_receiver
from southbound_kit.mock_receiver.wire import PLANE_A, PLANE_B, expect, request
from tests.fakes.southbound import adapter, example
from tests.fakes.southbound_ports import BridgeFixture


def proposal(service):
    view = expect(service.callback_url + PLANE_B + "snapshot?bypass_cache=1")
    draft = {**view["conformance"]["schedule"], "allocation_id": "T1-" + uuid4().hex}
    return dict(target="schedule", snapshot_id=view["snapshot_id"], idempotency_key=uuid4().hex, payload={"allocations": [draft]},
                expected_revisions={"schedule:ORD-A": view["revisions"]["schedule:ORD-A"]})


def reversal(receipt):
    return dict(idempotency_key=uuid4().hex, target="schedule", receipt=receipt)


class BufferEventsContract(TestCase):
    def test_opening_and_confirmed_movements_have_stable_ids_and_times(self):
        opening = example("automotive")
        start = "2026-12-03T08:02:00+08:00"
        finish = "2026-12-03T08:04:00+08:00"
        opening["executions"] = [
            dict(order_id="ORDER-A", execution_id="paint-1", unit_id="VIN-01", operation_id="paint",
                 actual_starts_at=start, completed_quantity=0),
            dict(order_id="ORDER-A", execution_id="weld-2", unit_id="VIN-02", operation_id="weld",
                 actual_ends_at=finish, completed_quantity=1),
        ]
        first, second = deepcopy(opening), deepcopy(opening)
        update_flow_buffers(first)
        update_flow_buffers(second)
        buffer = first["buffers"][0]
        self.assertEqual((buffer["initial_occupancy"], buffer["opening_occupants"]), (1, ["VIN-01"]))
        self.assertEqual((buffer["occupancy"], buffer["occupants"]), (1, ["VIN-02"]))
        events = first["buffer_events"]
        self.assertEqual([(e["unit_id"], e["kind"], e["occurred_at"]) for e in events], [
            ("VIN-01", "buffer_enter", opening["plant"]["shift_start"]),
            ("VIN-01", "buffer_exit", start), ("VIN-02", "buffer_enter", finish)])
        self.assertEqual(len({e["event_id"] for e in events}), len(events))
        self.assertEqual(events, second["buffer_events"])

    def test_runner_checks_all_station_references_before_any_write(self):
        for changed, path in (({"order_id": "absent"}, "$.order_id"), ({"unit_id": "absent"}, "$.unit_id"),
                              ({"operation_id": "absent"}, "$.operation_id"), ({"buffer_id": "PBS"}, "$.buffer_id"),
                              ({"kind": "operation_complete", "resource_id": "P1"}, "$.resource_id")):
            with self.subTest(changed=changed), adapter() as peer, running_receiver() as receiver:
                normal = peer.send

                def mixed_batch(url):
                    normal(url)
                    station = url + PLANE_A + "ingest/station-events"
                    first = {**peer.push["station_event"], "event_id": "other", "sequence_no": 2, **changed}
                    if "resource_id" in first:
                        first.pop("buffer_id")
                    expect(station, first)
                    expect(station, peer.push["station_event"])
                    return 200, {}

                with patch.object(peer, "send", side_effect=mixed_batch), patch.object(
                        peer, "route", wraps=peer.route) as routes:
                    result = run_conformance(peer.url, receiver)
                self.assertEqual(sum(call.args[0] == "snapshot" for call in routes.call_args_list), 2)
                gate = result["gates"][2]
                self.assertEqual(gate["status"], "FAIL")
                self.assertIn(path, gate["evidence"])
                self.assertEqual(peer.write_count, 0)


class ReferenceBridgeContract(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.journal = Path(folder) / "bridge.sqlite3"
        self.peer = BridgeFixture()

    def test_restart_replay_tamper_and_single_concurrent_write(self):
        with self.peer.serve(self.journal) as service:
            base = service.callback_url + PLANE_B
            body = proposal(service)
            barrier = Barrier(2)

            def send(_):
                barrier.wait(5)
                return expect(base + "commits", body, probe=True)

            with ThreadPoolExecutor(max_workers=2) as pool:
                replies = sorted(pool.map(send, (0, 1)), key=lambda r: r["replayed"])
            receipt, replay = replies
            self.assertIs(receipt["replayed"], False)
            self.assertEqual(replay, {**receipt, "replayed": True})
            self.assertEqual(len(self.peer.rows), 1)
            count = sum(call[0] == "POST" for call in self.peer.port.transport.calls)
            self.assertEqual(count, 1)
            tamper = {**body, "expected_revisions": {"schedule:ORD-A": "tamper"}}
            expect(base + "commits", tamper, status=409, probe=True)
            expect(base + "commits", {**body, "idempotency_key": uuid4().hex}, status=409, probe=True)
        with self.peer.serve(self.journal) as service:
            base = service.callback_url + PLANE_B
            self.assertEqual(expect(base + "commits", body, probe=True), replay)
            recovery = reversal(receipt)
            forged = {**receipt, "compensation_token": "unknown"}
            expect(base + "compensations", {**recovery, "receipt": forged}, status=403)
            self.assertEqual(len(self.peer.rows), 1)
            returned = expect(base + "compensations", recovery, probe=True)
            self.assertTrue(returned["restored"])
            self.assertEqual(self.peer.rows, {})
            self.assertEqual(returned["after_revisions"], receipt["before_revisions"])
        with self.peer.serve(self.journal) as service:
            base = service.callback_url + PLANE_B
            self.assertEqual(expect(base + "compensations", recovery), {**returned, "replayed": True})
            expect(base + "compensations", {**recovery, "reviewed": {}}, status=409)
            self.assertEqual(self.peer.rows, {})

    def test_reviewed_preview_must_match_latest_human_change(self):
        with self.peer.serve(self.journal) as service:
            base = service.callback_url + PLANE_B
            body = proposal(service)
            receipt = expect(base + "commits", body, probe=True)
            allocation = body["payload"]["allocations"][0]["allocation_id"]
            row = self.peer.rows[allocation]
            row.update(quantity=3, lastmodified="human-1")
            recovery = reversal(receipt)
            preview = expect(base + "compensations", recovery, status=409, probe=True)["error"]["details"]["recovery_preview"]
            self.assertEqual(preview[allocation]["current"]["quantity"], 3)
            row.update(quantity=4, lastmodified="human-2")
            refreshed = expect(base + "compensations", {**recovery, "reviewed": preview}, status=409, probe=True)
            latest = refreshed["error"]["details"]["recovery_preview"]
            self.assertEqual(latest[allocation]["current"]["quantity"], 4)
            self.assertEqual(self.peer.rows[allocation]["lastmodified"], "human-2")
            self.assertTrue(expect(base + "compensations", {**recovery, "reviewed": latest}, probe=True)["restored"])
            self.assertEqual(self.peer.rows, {})

    def test_independent_readback_failure_stays_failed_on_retry(self):
        with self.peer.serve(self.journal) as service:
            base = service.callback_url + PLANE_B
            body = proposal(service)
            with patch.object(self.peer.port, "read_allocations", return_value=()):
                status, error = request(base + "commits", body, probe=True)
            self.assertEqual((status, error["error"]["code"]), (409, "READBACK_MISMATCH"))
            self.assertEqual(self.peer.rows, {})
            self.assertEqual(request(base + "commits", body, probe=True)[1]["error"]["code"], "READBACK_MISMATCH")
            self.assertEqual(self.peer.rows, {})

    def test_execution_and_control_require_workstation_approval(self):
        with self.peer.serve(self.journal) as service:
            base = service.callback_url + PLANE_B
            for target, payload in (
                ("control", {"resource_ids": ["M1"], "structured_text": "test"}),
                ("execution", {"executions": [dict(execution_id="job", order_id="ORD-A", operation_id="cut",
                                                   state="scheduled", completed_quantity=0, resource_id="M1")]}),
            ):
                with self.subTest(target=target):
                    body = dict(target=target, snapshot_id=expect(base + "snapshot")["snapshot_id"], idempotency_key=uuid4().hex, expected_revisions={
                        target + (":M1" if target == "control" else ":ORD-A"): "v2"}, payload=payload)
                    expect(base + "commits", body, status=403)
            self.assertEqual(self.peer.bundle.execution.records, {})
            self.assertEqual(self.peer.bundle.control.programs, {})

    def test_exact_workstation_decision_covers_native_write_and_reverse(self):
        approved = set()
        self.peer.native_outputs()
        self.enterContext(patch.object(self.peer.controller.plc._program, "compile", return_value=b"test package"))

        def decide(action, digest, execute):
            if (action, digest) in approved:
                approved.remove((action, digest))
                execute()

        with self.peer.serve(self.journal, workstation_dispatch=decide) as service:
            namespace = service.config.plant_namespace
            base = service.callback_url + PLANE_B
            view = expect(base + "snapshot?bypass_cache=1")
            fixtures = (
                ("schedule", "ORD-A", proposal(service)["payload"]),
                ("execution", "ORD-A", {"executions": [{**view["executions"][0], "resource_id": "M1"}]}),
                ("control", "M1", {"resource_ids": ["M1"], "structured_text": self.peer.controller.changed}),
            )
            for target, key, payload in fixtures:
                with self.subTest(target=target):
                    view = expect(base + "snapshot?bypass_cache=true")
                    token = target + ":" + key
                    body = dict(target=target, snapshot_id=view["snapshot_id"], idempotency_key=uuid4().hex, payload=payload,
                                expected_revisions={token: view["revisions"][token]})
                    expect(base + "commits", body, status=403)
                    approved.add(("commit", sha256_hex(dict(action="commit", plant_namespace=namespace, request=body))))
                    receipt = expect(base + "commits", body)
                    self.assertNotEqual(receipt["before_revisions"], receipt["after_revisions"])
                    recovery = {**reversal(receipt), "target": target}
                    expect(base + "compensations", recovery, status=403)
                    approved.add(("compensate", sha256_hex(dict(action="compensate", plant_namespace=namespace,
                                                                request=recovery))))
                    self.assertTrue(expect(base + "compensations", recovery)["restored"])
                    self.assertFalse(approved)
            self.assertEqual(self.peer.card["workstation"], "M2")
            self.assertEqual(self.peer.controller.uploads, [self.peer.controller.changed, self.peer.controller.original])
            self.assertEqual(self.peer.rows, {})
