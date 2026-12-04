"""Witness one real ERPNext station report through the bridge, journal and replay HTTP APIs."""

from datetime import UTC, datetime
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from time import perf_counter, sleep
from urllib.parse import urlencode

from deploy.bootstrap.reset_shift import _dispatch_keys, reset_dispatches
from iuos.adapters.erpnext_dispatch import DOCTYPE
from iuos.app.config import load_config
from iuos.domain import sha256_hex
from southbound_kit.mock_receiver.wire import PLANE_B, expect
from tests.integration.twin_baseline import assert_clean
from tests.integration.automotive_scada import automotive_scada
from tests.integration.test_native_station_event import Reports


ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "iuos.toml"


def cleanup_dispatch(test, operations):
    before = _dispatch_keys(test.erp, test.aps, test.plant)
    ids = {sha256_hex((r["order_id"], r["operation_id"])) for r in operations}
    jobs = {sha256_hex((test.plant, "execution-" + key)) for key in ids}
    allocations = {prefix + "allocation-" + key for key in ids for prefix in ("", test.plant + ":")}
    test.assertTrue(set(before[0]) <= jobs and set(before[1]) <= allocations,
                    "Refusing fixture cleanup because this plant contains another dispatch")
    reset_dispatches(test.erp, test.aps, test.plant)
    test.assertEqual(_dispatch_keys(test.erp, test.aps, test.plant), ([], []))


def stage_shift(test, driver, master):
    test.assertEqual(_dispatch_keys(test.erp, test.aps, test.plant), ([], []))
    # Shared buffers and changeovers require a full shift. Validate every scheduled identity before approval.
    test.assertEqual(master["plant_namespace"], test.plant)
    routes = {"raw": "WPA", "white": "PA", "painted": "A"}
    vehicles = master["vehicles"]
    expected = {(v["order"], stage + "/" + v["id"], v["id"]) for v in vehicles for stage in routes[v["initial"]]}
    plan = driver._tool("iuos_plan_schedule", work_order_ids=sorted({v["order"] for v in vehicles}))
    test.assertTrue(plan["feasible"], plan)
    test.assertEqual({(r["order_id"], r["operation_id"], r["unit_id"]) for r in plan["operations"]}, expected)
    cert = driver._tool("iuos_verify_plan", plan_id=plan["plan_id"], include_plc_codegen=False)
    test.assertEqual((cert["verified"], cert["smt_status"]), (True, "UNSAT"))
    ticket = driver._tool("iuos_stage_dispatch", plan_id=plan["plan_id"], cert_id=cert["cert_id"])
    test.assertEqual((ticket["snapshot_id"], cert["snapshot_id"]), (plan["snapshot_id"], plan["snapshot_id"]))
    return plan, cert, ticket


def approve_shift(test, driver, plan, ticket):
    driver._decide(ticket["approval_id"], authenticated=False)
    test.assertEqual(_dispatch_keys(test.erp, test.aps, test.plant), ([], []))
    test.addCleanup(cleanup_dispatch, test, plan["operations"])
    outcome = driver._decide(ticket["approval_id"])
    test.assertEqual(outcome["status"], "committed", outcome)
    test.assertEqual([r["adapter"] for r in outcome["receipts"]], ["schedule", "execution"])
    return outcome["approval_id"]


def dispatch_shift(test, driver, master):
    plan, _, ticket = stage_shift(test, driver, master)
    return approve_shift(test, driver, plan, ticket)


def replay_at(driver, instant):
    return driver._request("GET", "/api/v1/twin/replay?" + urlencode({"at": instant}))[1]


def unit(frame, uid):
    row, = [u for u in frame["state"]["units"] if u["unit_id"] == uid]
    return row


def journal_event(test, driver, uid, at):
    path = driver.runtime.config.state_dir / "twin_journal.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
        rows = reader.execute("""SELECT id,delta FROM events WHERE stream='mes' AND
            route='ingest/station-events' AND json_extract(raw,'$.unit_id')=? AND
            json_extract(raw,'$.kind')='operation_start' AND occurred=?""",
                              (uid, int(datetime.fromisoformat(at).timestamp()))).fetchall()
    test.assertEqual(len(rows), 1, "The MES report must be journaled exactly once")
    eid, delta = rows[0]
    test.assertIsNotNone(delta, "The station event must reach the projection as a business delta")
    test.assertEqual(json.loads(delta)["unit_id"], uid)
    return eid


def witness_station(test, driver, server, order, uid):
    def push():
        return expect(server.bridge.callback_url + PLANE_B + "push-once",
                      {"receiver_url": f"http://127.0.0.1:{driver.port}"}, probe=True)
    push()
    # FUXA and the workstation have separate clocks. Bracket the ERP report on the reporting clock.
    latest = driver._request("GET", "/api/v1/twin/timeline")[1]["end_at"]
    end = min(datetime.now(UTC), datetime.fromisoformat(latest)).isoformat(timespec="seconds")
    before = replay_at(driver, end)
    prior = unit(before, uid)
    test.assertIsNone(prior["current_position"])
    test.assertEqual(prior, unit(driver._request("GET", "/api/v1/twin/live")[1], uid))
    doc, = test.erp.list(DOCTYPE, ["name"], [("order_id", "=", order), ("plant_namespace", "=", test.plant),
                                             ("operation_id", "=", "W/" + uid)])
    doc = test.erp.document("GET", DOCTYPE, doc["name"])
    test.assertEqual(doc["state"], "scheduled")
    # The two observations must occupy distinct protocol seconds even on the fastest workstation.
    remaining = datetime.fromisoformat(end).timestamp() + 1 - datetime.now(UTC).timestamp()
    if remaining > 0:
        sleep(remaining)
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    reports = Reports()
    reports.addCleanup, reports.operator = test.addCleanup, test.erp
    reports.track_events()
    event = reports.event(doc, "start", stamp)
    receipt = reports.send(event)
    test.assertEqual((receipt["state"], receipt["operation_id"]), ("running", doc["operation_id"]))
    test.assertEqual(reports.send(event), receipt)
    saved = test.erp.document("GET", DOCTYPE, doc["name"])
    test.assertEqual((saved["state"], datetime.fromisoformat(saved["actual_starts_at"])), ("running", datetime.fromisoformat(stamp)))
    test.assertGreater(push()["station_events"], 0)
    live = unit(driver._request("GET", "/api/v1/twin/live")[1], uid)
    test.assertEqual((live["current_position"]["ref_id"], live["evidence_kind"]), (saved["resource_id"], "confirmed"))
    test.assertGreater(live["position_revision"], prior["position_revision"])
    after = replay_at(driver, stamp)
    test.assertEqual(unit(after, uid), live)
    test.assertEqual(replay_at(driver, end), before)
    test.assertEqual(replay_at(driver, stamp), after)
    test.assertNotEqual(before["state_sha256"], after["state_sha256"])
    return dict(unit_id=uid, event_id=event["event_id"], journal_event_id=journal_event(test, driver, uid, stamp),
                actual_start=stamp, before_at=end,
                before_hash=before["state_sha256"], after_hash=after["state_sha256"], station=saved["resource_id"])


def run_automotive(test):
    test.connect(CONFIG, "plant.default.automotive")
    test.addCleanup(assert_clean, test)
    baseline = test.evidence()
    results = {}

    def restored():
        actual = test.evidence()
        test.assertEqual(actual, baseline, "Automotive plant business baseline changed")
        test.assertEqual(_dispatch_keys(test.erp, test.aps, test.plant), ([], []))
        if results:
            results.update(plant=test.plant, remaining_aps=0, remaining_mes=0, native_baseline=baseline,
                           restored_native_sha256=actual)
            (ROOT / ".tmp/t2/automotive.json").write_text(json.dumps(results, indent=2), encoding="utf-8")

    test.addCleanup(restored)
    master = json.loads((ROOT / "deploy/scenarios/automotive_shift.json").read_text(encoding="utf-8"))
    sample = next(v for v in master["vehicles"] if v["initial"] == "raw")
    config = test.enterContext(automotive_scada(test, load_config(CONFIG)))
    driver, server = test.start_twin(config)
    started = perf_counter()
    state = driver._request("GET", "/api/v1/state")[1]
    elapsed = perf_counter() - started
    test.assertFalse(state["snapshot_cached"])
    test.assertIn(sample["order"], state["orders"])
    live = driver._request("GET", "/api/v1/twin/live")[1]["state"]
    test.assertTrue(live["telemetry"])
    test.assertEqual({s["source"] for s in live["telemetry"]}, {"FUXA"})
    approval_id = dispatch_shift(test, driver, master)
    proof = witness_station(test, driver, server, sample["order"], sample["id"])
    test.assertTrue(driver.runtime.ring0.verify_audit_chain())
    test.assertLess(elapsed, 2.0)
    print(f"Automotive uncached state {elapsed:.3f}s, confirmed {proof['unit_id']} at {proof['station']}", flush=True)
    results.update(approval_id=approval_id, uncached_state_s=elapsed, native_station=proof)

