"""Exercise every conformance gate, the packet inspector, and certificate lifecycle over HTTP."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http.client import HTTPConnection
import json
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit
from urllib.request import urlopen

from southbound_kit.mock_receiver.runner import run_conformance
from southbound_kit.mock_receiver.server import running_receiver
from southbound_kit.mock_receiver.wire import PLANE_A, request
from tests.fakes.southbound import adapter, example


def verify_checksum(report):
    body = {k: v for k, v in report.items() if k != "sha256"}
    data = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256(data).hexdigest()


class ReceiverContract(TestCase):
    def test_dashboard_controls_certificate_and_target_switch(self):
        with running_receiver() as http, adapter() as peer, adapter() as other:
            http.witness = peer.witness
            api = http.base_url + "/api/mock/"
            self.assertEqual(request(api + "certificate")[0], 404)
            body = {"adapter_url": peer.url}
            self.assertEqual(request(api + "adapter", body)[1]["adapter_url"], peer.url)
            self.assertEqual(request(api + "snapshot", body)[1], peer.original)
            self.assertEqual(request(api + "dispatch", body)[0], 200)
            self.assertEqual(peer.state, peer.original)
            status, result = request(api + "run", body)
            self.assertEqual(status, 200)
            self.assertEqual([r["status"] for r in result["gates"]], ["PASS"] * 6, result)
            self.assertEqual(result["sha256"], verify_checksum(result))
            public = {k: v for k, v in result.items() if k not in ("sha256", "certificate_sha256")}
            self.assertEqual(result["certificate_sha256"], verify_checksum(public))
            self.assertTrue(result["conformance_passed"])
            self.assertTrue(result["write_and_recovery_evidence"]["recovery"]["reviewed_recovery"])
            self.assertTrue(result["receiver_self_check"]["ordered_journal"]["restart_deduplicated"])
            self.assertEqual(result["capability_matrix"]["aps_schedule"],
                             dict.fromkeys(("read", "write", "version_conflict", "compensate"), "PASS"))
            self.assertEqual(request(api + "certificate"), (200, result))
            self.assertEqual(peer.write_count, 2)
            self.assertEqual(peer.state, peer.original)
            self.assertEqual(request(api + "adapter", {"adapter_url": other.url})[0], 200)
            self.assertEqual(request(api + "certificate")[0], 404)

    def test_broken_peers_never_earn_a_certificate(self):
        faults = (("clock", 1), ("link", 2), ("missing_event", 3), ("tokens", 4),
                  ("read_back", 5), ("stale_accepted", 5), ("stale_side_effect", 5), ("rollback", 6))
        for fault, number in faults:
            with self.subTest(fault=fault), running_receiver(push_timeout=.1) as http, adapter(fault) as peer:
                http.witness = peer.witness
                report = run_conformance(peer.url, http)
                self.assertFalse(report["passed"])
                self.assertNotIn("sha256", report)
                self.assertEqual(report["gates"][number-1]["status"], "FAIL", report)
                self.assertEqual(request(http.base_url + "/api/mock/certificate")[0], 404)
                if fault != "rollback":
                    self.assertEqual(peer.state, peer.original)

    def test_tampered_event_that_receiver_silently_accepts_fails_gate_three(self):
        with running_receiver() as http, adapter() as peer:
            http.witness = peer.witness
            accept = http.state._accept
            def broken(route, body):
                status, result = accept(route, body)
                return (200, {"replayed": True}) if status == 409 else (status, result)
            with patch.object(http.state, "_accept", broken):
                report = run_conformance(peer.url, http)
            self.assertEqual(report["gates"][2]["status"], "FAIL")
            self.assertEqual(peer.write_count, 0)

    def test_atomic_station_replay_and_precise_chinese_errors(self):
        push = example("push")
        with running_receiver() as http:
            url = http.base_url + PLANE_A
            self.assertEqual(request(url + "register", push["register"])[0], 200)
            ev = url + "ingest/station-events"
            with ThreadPoolExecutor(max_workers=5) as pool:
                results = list(pool.map(lambda _: request(ev, push["station_event"]), range(6)))
            self.assertEqual([s for s, _ in results], [200] * 6)
            self.assertEqual(len({r["receipt_id"] for _, r in results}), 1)
            self.assertEqual(sum(r["replayed"] for _, r in results), 5)
            self.assertEqual(request(ev, {**push["station_event"], "completed_quantity": 9})[0], 409)
            status, error = request(ev, {**push["station_event"], "occurred_at": "bad"})
            self.assertEqual((status, error["error"]["field_path"]), (422, "$.occurred_at"))
            self.assertRegex(error["error"]["message"], "[\u3400-\u9fff]")

    def test_inspector_treats_untrusted_fields_as_text(self):
        marker = '<img src=x onerror="window.injection=true">'
        push = example("push")
        with running_receiver() as http:
            request(http.base_url + PLANE_A + "register", {**push["register"], "adapter_name": marker})
            with urlopen(http.base_url) as res:
                html = res.read().decode()
                self.assertIn("script-src 'self'", res.headers["Content-Security-Policy"])
            with urlopen(http.base_url + "/dashboard.js") as res:
                script = res.read().decode()
            self.assertNotIn(marker, html)
            self.assertNotRegex(script, r"innerHTML|outerHTML|document\.write|insertAdjacentHTML|\beval\(")
            self.assertIn("textContent", script)
            with urlopen(http.base_url + "/api/mock/events", timeout=3) as sse:
                self.assertEqual(sse.headers.get_content_type(), "text/event-stream")
                line = next(line for line in sse if line.startswith(b"data: "))
                self.assertEqual(json.loads(line[6:])["registrations"][0]["adapter_name"], marker)
            conn = HTTPConnection(urlsplit(http.base_url).netloc)
            try:
                conn.request("POST", "/api/mock/run", "{}", {"Origin": "https://outside.invalid",
                                                             "Content-Type": "application/json"})
                self.assertEqual(conn.getresponse().status, 403)
            finally:
                conn.close()
