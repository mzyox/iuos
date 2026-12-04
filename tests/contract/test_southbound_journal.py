"""Stream integrity, durable receipts, and telemetry projection through the receiver API."""

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from southbound_kit.mock_receiver.server import running_receiver
from southbound_kit.mock_receiver.wire import PLANE_A, request
from tests.fakes.southbound import example
from tests.fakes.southbound_resume import archive


def reading(number, stream="scada", **extra):
    row = deepcopy(example("push")["telemetry"])
    row.update(protocol_version="1.0", schema_version="1.0", source_id="edge", stream_id=stream,
               sequence_no=number, occurred_at="2026-12-03T08:00:00+08:00",
               event_id=f"edge-{stream}-{number}", **extra)
    return row


@contextmanager
def receiver_process(db):
    # With -S no site packages are used. Own the server process, not the Windows venv redirector.
    python = sys._base_executable if os.name == "nt" and sys.prefix != sys.base_prefix else sys.executable
    command = [python, "-B", "-S", "-m", "southbound_kit.mock_receiver", "serve",
               "--port", "0", "--db", str(db)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc, ThreadPoolExecutor(1) as pool:
        try:
            url = pool.submit(proc.stdout.readline).result(timeout=8).decode().strip()
            if not url.startswith("http://"):
                raise AssertionError(proc.stderr.read().decode(errors="replace"))
            yield url + PLANE_A
        finally:
            proc.terminate()
            proc.wait(8)


class EventJournalContract(TestCase):
    def test_strict_receiver_reports_unknown_field_path_without_changing_default(self):
        push = {**example("push")["register"], "plant_extension": {"revision": 2}}
        with running_receiver() as normal:
            self.assertEqual(request(normal.base_url + PLANE_A + "register", push)[0], 200)
        with running_receiver(strict_unknown_fields=True) as strict:
            status, reply = request(strict.base_url + PLANE_A + "register", push)
            self.assertEqual((status, reply["error"]["field_path"]), (422, "$.plant_extension"))

    def test_strict_push_capture_is_scoped_to_the_target(self):
        push = example("push")["register"]
        trial = {**push, "plant_extension": "unknown"}
        with running_receiver() as http:
            url = http.base_url + PLANE_A + "register"
            with http.state.capture_pushes(push["callback_base_url"], strict_unknown_fields=True):
                self.assertEqual(request(url, trial)[0], 422)
                other = {**trial, "plant_namespace": "other", "callback_base_url": "http://127.0.0.1:8999"}
                self.assertEqual(request(url, other)[0], 200)
            self.assertEqual(request(url, trial)[0], 200)

    def test_process_termination_preserves_committed_receipt(self):
        with TemporaryDirectory() as temp:
            db = Path(temp, "receiver.sqlite3")
            with receiver_process(db) as url:
                self.assertEqual(request(url + "register", example("push")["register"])[0], 200)
                status, ack = request(url + "ingest/telemetry", reading(1))
                self.assertEqual((status, ack["acked_sequence_no"], ack["replayed"]), (200, 1, False))
            with receiver_process(db) as url:
                self.assertEqual(request(url + "ingest/telemetry", reading(1)), (200, {**ack, "replayed":True}))
                next_ack = request(url + "ingest/telemetry", reading(2))[1]
                self.assertEqual(next_ack["acked_sequence_no"], 2)

    def test_resume_pages_fill_the_real_hole_without_duplicate_projection(self):
        events = [{"route": "ingest/telemetry", "body": reading(i)} for i in (1, 2, 3)]
        with archive(events) as (adapter, queries), running_receiver() as http:
            register = {**example("push")["register"], "callback_base_url": adapter}
            url = http.base_url + PLANE_A
            request(url + "register", register)
            request(url + "ingest/telemetry", reading(3))
            key = dict(plant_namespace=register["plant_namespace"], source_id="edge", stream_id="scada")
            status, result = request(http.base_url + "/api/mock/resume", key)
            self.assertEqual((status, result["method"], result["acked_sequence_no"]), (200, "events", 3))
            self.assertEqual([q["after_sequence_no"] for _, q in queries], [["0"], ["1"]])
            self.assertEqual(len(http.state.journal.history()), 3)
            gaps = http.state.overview()["sequence_gaps"]
            self.assertEqual(gaps[0]["resolution"], "replayed")

    def test_expired_history_rebuilds_all_snapshot_frontiers_and_preserves_gap_evidence(self):
        view = example("automotive")
        view.update(event_watermarks={"scada": 3, "mes": 5}, snapshot_id="baseline-3")
        with archive([], view, expired=True) as (adapter, queries), running_receiver() as http:
            register = {**example("push")["register"], "callback_base_url": adapter}
            url = http.base_url + PLANE_A
            request(url + "register", register)
            request(url + "ingest/telemetry", reading(3))
            keys = dict(plant_namespace=register["plant_namespace"], source_id="edge", stream_id="scada")
            command = http.base_url + "/api/mock/resume"
            view["consistency"] = "unverified"
            self.assertEqual(request(command, keys)[0], 422)
            self.assertEqual(http.state.overview()["stream_watermarks"][0]["acked_sequence_no"], 0)
            view["consistency"] = "revision_checked"
            status, result = request(command, keys)
            self.assertEqual((status, result.get("method"), result.get("acked_sequence_no")), (200, "snapshot", 3), result)
            self.assertEqual(queries[-1][1], {"bypass_cache": ["true"]})
            state = http.state.overview()
            self.assertTrue(any(g["resolution"] == "snapshot" and g["snapshot_id"] == "baseline-3"
                                for g in state["sequence_gaps"]))
            self.assertEqual({r["stream_id"]:r["acked_sequence_no"] for r in state["stream_watermarks"]},
                             {"scada":3, "mes":5})
            self.assertEqual({d["resource_id"] for d in state["device_states"]},
                             {s["resource_id"] for s in view["telemetry"]})
            self.assertTrue(request(url + "ingest/telemetry", reading(1))[1]["late_ignored"])

    def test_restart_restores_contiguous_offset_and_original_receipt(self):
        first, second, third = (reading(i) for i in (1, 2, 3))
        with TemporaryDirectory() as temp:
            path = Path(temp, "audit.sqlite")
            with running_receiver(db_path=path) as http:
                url = http.base_url + PLANE_A
                self.assertEqual(request(url + "register", example("push")["register"])[0], 200)
                receipt = request(url + "ingest/telemetry", third)[1]
                self.assertEqual(receipt["acked_sequence_no"], 0)
                self.assertEqual(receipt["sequence_gap"]["observed_sequence_no"], 3)
                self.assertIn("received_at", receipt)
                self.assertEqual(request(url + "ingest/telemetry", first)[1]["acked_sequence_no"], 1)
            with running_receiver(db_path=path) as http:
                url = http.base_url + PLANE_A + "ingest/telemetry"
                self.assertEqual(request(url, third), (200, {**receipt, "replayed": True}))
                self.assertEqual(request(url, second)[1]["acked_sequence_no"], 3)
                info = request(http.base_url + "/api/mock/state")[1]
                self.assertEqual(info["sequence_gaps"][0]["resolution"], "replayed")
                self.assertEqual(info["device_states"][0]["event_id"], third["event_id"])
                conflict = request(url, {**second, "event_id": "collision"})
                self.assertEqual((conflict[0], conflict[1]["error"]["code"]), (409, "IDEMPOTENCY_CONFLICT"))

    def test_late_readings_and_equal_instants_on_distinct_streams(self):
        with running_receiver() as http:
            url = http.base_url + PLANE_A
            request(url + "register", example("push")["register"])
            winner = reading(1, "z")
            older = reading(1, "a")
            older["occurred_at"] = "2026-12-03T00:00:00+00:00"
            url += "ingest/telemetry"
            self.assertFalse(request(url, winner)[1]["late_ignored"])
            self.assertTrue(request(url, older)[1]["late_ignored"])
            history = request(http.base_url + "/api/mock/journal")[1]["events"]
            self.assertEqual([r["body"]["event_id"] for r in history], [older["event_id"], winner["event_id"]])
            latest = request(http.base_url + "/api/mock/state")[1]["device_states"]
            self.assertEqual([r["event_id"] for r in latest], [winner["event_id"]])

    def test_missing_envelope_fields_are_rejected_before_ingest(self):
        with running_receiver() as http:
            url = http.base_url + PLANE_A
            request(url + "register", example("push")["register"])
            for field in ("protocol_version", "schema_version", "source_id", "stream_id",
                          "occurred_at", "sequence_no", "event_id"):
                body = reading(1)
                del body[field]
                with self.subTest(field=field):
                    status, reply = request(url + "ingest/telemetry", body)
                    self.assertEqual(status, 422)
                    self.assertEqual(reply["error"]["field_path"], "$." + field)
            for value in (0, -1, True, "1"):
                body = {**reading(1), "sequence_no": value}
                self.assertEqual(request(url + "ingest/telemetry", body)[0], 422)
