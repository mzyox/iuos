"""Time the real HTTP, SQLite and SSE paths against a thousand-car line."""

from contextlib import ExitStack, closing
from copy import deepcopy
from http.client import HTTPConnection
import gzip
import json
import math
import os
from pathlib import Path
import platform
import sqlite3
from random import Random
from tempfile import TemporaryDirectory
from threading import Thread
from time import perf_counter
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlencode

from iuos.app.events import EventBus
from iuos.app.http_api import _Handler, create_http_server
from tests.fakes.automotive_emitter import AutomotiveEmitter
from tests.fakes.southbound_resume import archive


ROOT = Path(__file__).resolve().parents[2]
COUNT = 1200


def cpu_model():
    if os.name == "nt":
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            return winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
    return platform.processor() or platform.machine()


def percentiles(samples):
    values = sorted(x * 1000 for x in samples)
    return {f"p{q}_ms": round(values[math.ceil(len(values) * q / 100) - 1], 3) for q in (50, 95)}


def line():
    model = AutomotiveEmitter(units=1000)
    resources = model.state["resources"]
    template = resources[0]
    for index in range(len(resources), 200):
        extra = deepcopy(template)
        extra.update(resource_id=f"parallel-{index}")
        extra["layout"].update(lane_index=index, upstream_ids=[], downstream_ids=[])
        resources.append(extra)
    return model


def packets(model):
    template = model.push["telemetry"]
    start = template["sequence_no"]
    for index in range(COUNT):
        at = model.time(3 + index // 100)
        sample = {**template["samples"][0], "observed_at": at,
                  "resource_id": model.state["resources"][index % 200]["resource_id"]}
        yield dict(template, occurred_at=at, samples=[sample], sequence_no=start + index + 1,
                   event_id=f"bench-{index}")


def server_for(stack, model, url, temp):
    config = SimpleNamespace(plant_namespace=model.state["plant_namespace"], state_dir=temp,
                             raw_config={"southbound": {"adapter_url": url}})
    runtime = SimpleNamespace(config=config, events=EventBus(), coordinator=SimpleNamespace(get_ticket=None), dsh_bridge=SimpleNamespace(set_mcp_url=lambda url: None))
    server = stack.enter_context(create_http_server(runtime, "127.0.0.1", 0))
    thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    stack.callback(thread.join, 5)
    stack.callback(server.shutdown)
    return server


def call(conn, method, path, body=None):
    data = json.dumps(body).encode() if body else None
    conn.request(method, path, data, {"Content-Type": "application/json", "Accept-Encoding": "gzip"})
    response = conn.getresponse()
    data = response.read()
    if response.status != 200:
        raise AssertionError(f"{path} HTTP {response.status} {data[:500]!r}")
    return gzip.decompress(data) if response.getheader("Content-Encoding") == "gzip" else data


class TwinScaleBenchmarks(TestCase):
    def test_hot_reads_arbitrary_replay_and_push(self):
        model = line()
        self.assertEqual(sum(u["unit_kind"] == "primary" for u in model.state["units"]), 1000)
        self.assertEqual(len(model.state["resources"]), 200)
        with ExitStack() as stack:
            stack.enter_context(patch.object(_Handler, "log_message", lambda *args: None))
            temp = stack.enter_context(TemporaryDirectory(dir=ROOT / ".tmp"))
            url, queries = stack.enter_context(archive([], model.state))
            server = server_for(stack, model, url, temp)
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=30)
            stack.callback(conn.close)
            call(conn, "POST", "/api/southbound/v1/register", dict(model.push["register"], callback_base_url=url))
            push, rate, duplicates = self.stream(stack, server, conn, model)
            with closing(sqlite3.connect(Path(temp) / "twin_journal.sqlite3")) as db:
                count, deltas, events = db.execute("SELECT count(*), count(delta), count(DISTINCT id) FROM events").fetchone()
            self.assertEqual((count, deltas, events), (COUNT, COUNT, COUNT))
            measurements = self.read_states(conn, model)
            self.assertTrue(all(q[0].endswith("/snapshot") for q in queries))
        report = dict(cpu=cpu_model(), logical_cpus=os.cpu_count(), os=platform.platform(),
                      python=platform.python_version(), primary_units=1000, resources=200, events=COUNT,
                      cache="hot live mirror; SQLite WAL keyframes and deltas; HTTP loopback with gzip, full decoded response bytes",
                      live_samples=60, replay_samples=40, sse_samples=len(push), sse=percentiles(push),
                      events_per_second=round(rate, 2), duplicate_postings=duplicates, **measurements)
        report["verification_id"] = os.getenv("IUOS_T4_VERIFICATION_ID")
        from scripts.twin_sla_report import record_scale
        record_scale(ROOT, report)
        print("Twin scale " + json.dumps(report), flush=True)
        self.assertLess(report["live"]["p95_ms"], 20)
        self.assertLess(report["replay"]["p95_ms"], 500)
        self.assertLess(report["sse"]["p95_ms"], 500)
        self.assertGreaterEqual(rate, 100)
        self.assertEqual(duplicates, 0)

    def stream(self, stack, server, conn, model):
        channel = HTTPConnection("127.0.0.1", server.server_port, timeout=30)
        stack.callback(channel.close)
        channel.request("GET", "/api/v1/events")
        sse = channel.getresponse()
        stack.callback(sse.close)
        self.assertEqual([sse.readline(), sse.readline()], [b": connected\n", b"\n"])
        rows = list(packets(model))
        path = "/api/southbound/v1/ingest/telemetry"
        started, latency = perf_counter(), []
        with server.runtime.events.subscribe() as queue:
            for row in rows:
                begin = perf_counter()
                reply = json.loads(call(conn, "POST", path, row))
                self.assertFalse(reply["replayed"])
                self.assertEqual(sse.readline(), b"event: twin.updated\n")
                self.assertTrue(sse.readline().startswith(b"data: "))
                self.assertEqual(sse.readline(), b"\n")
                latency.append(perf_counter() - begin)
            rate = len(rows) / (perf_counter() - started)
            self.assertEqual(queue.qsize(), len(rows))
            for row in rows[::19]:
                self.assertTrue(json.loads(call(conn, "POST", path, row))["replayed"])
            duplicates = queue.qsize() - len(rows)
        return latency, rate, duplicates

    def read_states(self, conn, model):
        rng, hashes, result = Random(42), {}, {}
        for mode, count in (("live", 60), ("replay", 40)):
            samples = []
            for _ in range(count):
                at = model.time(rng.randrange(2, 15))
                path = "/api/v1/twin/" + mode + ("?" + urlencode({"at": at}) if mode == "replay" else "")
                begin = perf_counter()
                payload = call(conn, "GET", path)
                samples.append(perf_counter() - begin)
                result_body = json.loads(payload)
                self.assertEqual(len(result_body["state"]["units"]), len(model.state["units"]))
                if mode == "replay":
                    digest = result_body["state_sha256"]
                    self.assertEqual(hashes.setdefault(at, digest), digest)
            result[mode] = percentiles(samples)
        return result
