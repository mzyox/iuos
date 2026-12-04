"""Measure cockpit endpoints and independently read the bridge's durable commit receipts."""

from contextlib import closing
from datetime import datetime
from http.client import HTTPConnection
import json
from time import perf_counter
from urllib.parse import urlencode

from tests.contract.test_twin_scale_benchmarks import call, percentiles


RUNS = "/api/v1/twin/what-if/runs"
METRICS = {"makespan_s", "throughput_units", "tardiness_s", "utilization", "blocking_time_s",
           "starvation_time_s", "setup_time_s", "buffer_peak", "material_shortage", "wip"}


def receipts(server):
    with server.bridge.ledger.db() as db:
        rows = db.execute("SELECT data FROM requests WHERE kind='commit' AND plant=?",
                          (server.bridge.config.plant_namespace,)).fetchall()
    return [json.loads(data) for data, in rows]


def check_fresh(test, response, server, cut):
    if not response["stale_simulation"]:
        return
    samples = {s["resource_id"]: s for s in cut["telemetry"]}
    evidence = []
    with server.bridge.ledger.db() as db:
        rows = db.execute("SELECT document FROM events WHERE plant=? AND stream='telemetry' AND seq>? ORDER BY seq",
                          (test.plant, cut["event_watermarks"].get("telemetry", 0)))
        for data, in rows:
            event = json.loads(data)
            for sample in event["samples"]:
                key = sample["resource_id"]
                previous = samples.get(key, {})
                evidence.append((key, {k: (previous.get(k), val) for k, val in sample.items() if previous.get(k) != val}))
                samples[key] = sample
    test.fail(f"Simulation became stale: {response['stale_reasons']}, native observations: {evidence}")


def measure_live(test, driver, order):
    start = perf_counter()
    state = driver._request("GET", "/api/v1/state")[1]
    elapsed = perf_counter() - start
    test.assertIs(state["snapshot_cached"], False)
    test.assertIn(order, state["orders"])
    test.assertLess(elapsed, 2)
    samples = []
    with closing(HTTPConnection("127.0.0.1", driver.port, timeout=10)) as conn:
        for _ in range(30):
            start = perf_counter()
            raw = call(conn, "GET", "/api/v1/twin/live")
            samples.append(perf_counter() - start)
            frame = json.loads(raw)
            test.assertEqual(frame["mode"], "live")
            test.assertEqual(frame["state"]["plant_namespace"], test.plant)
            test.assertTrue(frame["state"]["telemetry"])
    live = dict(samples=len(samples), **percentiles(samples))
    test.assertLess(live["p95_ms"], 20)
    return dict(uncached_state_s=elapsed, live=live)


def simulate(test, driver, server, plan, proof, ticket):
    test.assertTrue(proof["verified"])
    test.assertEqual(proof["smt_status"], "UNSAT")
    test.assertEqual(ticket["status"], "pending")
    keys = ("plan_id", "snapshot_id")
    binding = {key: plan[key] for key in keys}
    for artifact in (proof, ticket):
        test.assertEqual(binding, {key: artifact[key] for key in keys})
    test.assertFalse(receipts(server))
    # Native seed documents may predate today's cut. Exercise an entire shift forward from that exact cut.
    cut = driver.runtime.plan_wire_cuts[plan["snapshot_id"]]
    plant = cut["plant"]
    elapsed_shift = int((datetime.fromisoformat(cut["as_of"]) - datetime.fromisoformat(plant["shift_start"])).total_seconds())
    shift = plant["horizon_s"]
    test.assertGreater(shift, 0)
    assumptions = {"horizon_s": max(0, elapsed_shift) + shift}
    start = perf_counter()
    run = driver._request("POST", RUNS, dict(**binding, assumptions=assumptions))[1]
    elapsed = perf_counter() - start
    test.assertLess(elapsed, 5)
    test.assertEqual(binding, {key: run[key] for key in keys})
    check_fresh(test, run, server, cut)
    test.assertEqual(run["evidence_kind"], "simulated")
    for track in ("baseline", "candidate", "delta"):
        test.assertEqual(set(run["metrics"][track]), METRICS)
    test.assertEqual(set(run["improvement_direction"]), METRICS)
    route = RUNS + "/" + run["run_id"]
    end = run["timeline"]["end_s"]
    test.assertGreaterEqual(run["timeline"]["forecast_horizon_s"], shift)
    test.assertGreater(end, 0)
    for offset in sorted({0, end // 2, end}):
        frame = driver._request("GET", f"{route}/frame?offset_s={offset}")[1]
        test.assertEqual((frame["offset_s"], frame["evidence_kind"]), (offset, "simulated"))
        check_fresh(test, frame, server, cut)
        for track in ("baseline", "candidate"):
            test.assertEqual(frame[track]["evidence_kind"], "simulated")
            test.assertTrue(frame[track]["stations"] and frame[track]["units"])
            test.assertEqual({row["evidence_kind"] for row in frame[track]["units"]}, {"simulated"})
    commits = len(receipts(server))
    test.assertEqual(commits, 0)
    pending = driver._request("GET", "/api/v1/approvals")[1]
    matches = [item["approval_id"] for item in pending if item["status"] == "pending"
               and all(item[key] == run[key] for key in keys)]
    test.assertEqual(matches, [ticket["approval_id"]])
    return dict(**binding, approval_id=ticket["approval_id"], cert_id=proof["cert_id"], what_if_s=elapsed,
                what_if_commits=commits, simulated_metrics=sorted(METRICS), run_id=run["run_id"],
                forecast_horizon_s=run["timeline"]["forecast_horizon_s"])


def stale(test, driver, run_id):
    detail = driver._request("GET", RUNS + "/" + run_id)[1]
    test.assertIs(detail["stale_simulation"], True)
    test.assertEqual(detail["status"], "STALE_SIMULATION")
    test.assertTrue(any("execution" in reason or "mes" in reason for reason in detail["stale_reasons"]),
                    detail["stale_reasons"])
    return detail["stale_reasons"]


def measure_replay(test, driver, expected):
    test.assertEqual(len(set(expected.values())), 2, "A native state change must bracket the two replay hashes")
    samples = []
    for _ in range(10):
        for at, digest in expected.items():
            start = perf_counter()
            frame = driver._request("GET", "/api/v1/twin/replay?" + urlencode({"at": at}))[1]
            samples.append(perf_counter() - start)
            test.assertEqual(frame["state_sha256"], digest)
    result = dict(samples=len(samples), **percentiles(samples), hashes=expected)
    test.assertLess(result["p95_ms"], 500)
    return result


def discrete_execution_change(test, live, server, order, previous):
    def assignment(resource, start, end):
        return {"resource_id": resource or "", "starts_at": datetime.fromisoformat(start).timestamp() if start else None,
                "ends_at": datetime.fromisoformat(end).timestamp() if end else None}

    before = {key: assignment(r.resource_id, r.starts_at, r.ends_at) for key, r in previous.items()}
    native = server.bridge.source.adapters.execution.read_executions([order])
    after = {r.execution_id: assignment(r.resource_id, r.starts_at, r.ends_at) for r in native}
    displayed = {r["execution_id"]: assignment(r.get("resource_id"), r.get("starts_at"), r.get("ends_at"))
                 for r in live["executions"] if r["order_id"] == order}
    test.assertEqual(displayed, after)
    test.assertTrue(after)
    test.assertNotEqual(before, after)
    # The fixture has a separate in-progress job. Never call the new scheduled assignments confirmed positions.
    reports = {(r.get("unit_id"), r.get("resource_id")): r for r in live["executions"]
               if r["state"] == "running" and r.get("actual_starts_at")}
    confirmed = []
    for unit in live["units"]:
        if unit["evidence_kind"] != "confirmed" or not unit.get("current_position"):
            continue
        station = unit["current_position"]["ref_id"]
        report = reports[unit["unit_id"], station]
        confirmed.append(dict(order_id=report["order_id"], unit_id=unit["unit_id"], station=station,
                              actual_starts_at=report["actual_starts_at"], execution_id=report["execution_id"]))
    test.assertTrue(confirmed)
    return dict(approved_order_id=order, before_approval=before, while_committed=after, confirmed_mes_starts=confirmed)


def check_receipts(test, driver, server, expected):
    commits = receipts(server)
    targets = [row["receipt"]["target"] for row in commits]
    test.assertCountEqual(targets, expected)
    duplicates = len(targets) - len(set(targets))
    unauthorized = sum(row.get("approved") is not True or row.get("probe") is not False for row in commits)
    test.assertFalse(server.bridge.ledger.unresolved())
    test.assertEqual((duplicates, unauthorized), (0, 0))
    audit = driver._tool("iuos_audit_trace")
    test.assertTrue(audit["entries"] and audit["chain_valid"])
    return dict(authorized_commit_targets=targets, duplicate_postings=duplicates,
                unauthorized_production_writes=unauthorized, audit_chain_valid=audit["chain_valid"])
