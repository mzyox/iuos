"""Qualify both T4 loops on the dedicated four-product validation stack."""

from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
import json
import os
from unittest import TestCase, skipUnless

from iuos.app.config import load_config
from southbound_kit.mock_receiver.wire import PLANE_B, expect
from tests.integration import test_native_twin_t2_e2e as t2
from tests.integration import twin_automotive as auto
from tests.integration.automotive_scada import automotive_scada
from tests.integration.southbound_material_fixture import multiwarehouse
from tests.integration.southbound_native_fixtures import discrete_order
from tests.integration.test_native_southbound_conformance import OT, ROOT
from tests.integration.twin_baseline import counts
from tests.integration.twin_closed_loop_observations import (
    check_receipts, discrete_execution_change, measure_live, measure_replay, simulate, stale,
)


OUTPUT = ROOT / ".tmp/t4"


def automotive(test, config):
    master = json.loads((ROOT / "deploy/scenarios/automotive_shift.json").read_text(encoding="utf-8"))
    sample = next(vehicle for vehicle in master["vehicles"] if vehicle["initial"] == "raw")
    config = test.enterContext(automotive_scada(test, config))
    driver, server = test.start_twin(config)
    result = measure_live(test, driver, sample["order"])
    plan, cert, ticket = auto.stage_shift(test, driver, master)
    result.update(simulate(test, driver, server, plan, cert, ticket))
    auto.approve_shift(test, driver, plan, ticket)
    witness = auto.witness_station(test, driver, server, sample["order"], sample["id"])
    result["station"] = witness
    expected = {witness["before_at"]: witness["before_hash"], witness["actual_start"]: witness["after_hash"]}
    result.update(replay=measure_replay(test, driver, expected), stale_reasons=stale(test, driver, result["run_id"]))
    result.update(check_receipts(test, driver, server, ["schedule", "execution"]))
    return result


def discrete(test, config):
    order = discrete_order(test)
    config, _ = multiwarehouse(test, config, order)
    anchor = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    config = replace(config, raw_config={**config.raw_config, "runtime": {
        **config.raw_config["runtime"], "shift_started_at": anchor}})
    driver, server = test.start_twin(config)
    result = measure_live(test, driver, order)
    plan, cert = driver._plan_and_verify(order)
    ticket = driver._tool("iuos_stage_dispatch", plan_id=plan["plan_id"], cert_id=cert["cert_id"])
    result.update(simulate(test, driver, server, plan, cert, ticket))
    driver._decide(ticket["approval_id"], authenticated=False)
    rows = driver._rows(order)
    control_port = server.bridge.source.adapters.control
    versions = {r.resource_id: r.program_version for r in control_port.read_control()}
    before = driver._request("GET", "/api/v1/twin/live")[1]["state"]["as_of"]
    hashes = {before: auto.replay_at(driver, before)["state_sha256"]}

    def observe():
        url = f"http://127.0.0.1:{driver.port}"
        pushed = expect(server.bridge.callback_url + PLANE_B + "push-once", {"receiver_url": url}, probe=True)
        test.assertGreater(pushed["domain_events"], 0)
        live = driver._request("GET", "/api/v1/twin/live")[1]["state"]
        result["execution"] = discrete_execution_change(test, live, server, order, rows[1])
        hashes[live["as_of"]] = auto.replay_at(driver, live["as_of"])["state_sha256"]
        result.update(replay=measure_replay(test, driver, hashes), stale_reasons=stale(test, driver, result["run_id"]))

    result["recovery"] = test.exercise_saga(driver, server, order, ticket, rows, versions, observe=observe)
    test.assertEqual(driver._rows(order), rows)
    test.assertEqual({r.resource_id: r.program_version for r in control_port.read_control()}, versions)
    result.update(check_receipts(test, driver, server, ["schedule", "execution", "control"]))
    return result


@skipUnless(os.getenv("IUOS_RUN_TWIN_T4_E2E") == "1", "requires dedicated local four-product validation stack")
class NativeTwinClosedLoop(TestCase):
    def setUp(self):
        t2.NativeTwinT2.setUp(self)  # Share exclusive ownership with the T2 validation suite.
        OUTPUT.mkdir(parents=True, exist_ok=True)

    def qualify(self, name, path, run):
        plant = "plant.default." + name
        output = OUTPUT / (plant + ".json")
        output.unlink(missing_ok=True)
        fixture = t2.NativeTwinT2()
        fixture.connect(path, plant)
        before = fixture.evidence()
        self.assertFalse(any(counts(fixture).values()), "Validation plant has residual business documents")
        try:
            with ExitStack() as owned:
                fixture.addCleanup = owned.callback
                fixture.enterContext = owned.enter_context
                result = run(fixture, load_config(path))
        finally:
            after = fixture.evidence()
            self.assertEqual(after, before, "Effective native business/OT baseline changed after fixture teardown")
            residual = counts(fixture)
            self.assertFalse(any(residual.values()), residual)
        result.update(plant_namespace=plant, before_native_sha256=before, restored_native_sha256=after,
                      residual_business_records=sum(residual.values()), residual_counts=residual,
                      verification_id=os.getenv("IUOS_T4_VERIFICATION_ID"))
        output.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"{plant}: state {result['uncached_state_s']:.3f}s, What-If {result['what_if_s']:.3f}s, "
              f"Live P95 {result['live']['p95_ms']}ms, Replay P95 {result['replay']['p95_ms']}ms", flush=True)

    def test_automotive(self):
        self.qualify("automotive", auto.CONFIG, automotive)

    def test_discrete(self):
        self.qualify("discrete", OT, discrete)
