"""Maximum wait must cross the protocol boundary and remain observable in a disturbed twin."""
from unittest import TestCase

from iuos.domain.constraint_coverage import CONSTRAINT_COVERAGE, STAGES
from southbound_kit.mock_receiver.validation import validate, ValidationError
from tests.fakes.coverage_cases import cut, FLOW, JOB, stamp
from tests.contract.test_twin_simulation_disruptions import disrupted_cell
from twin_hub.simulation import RunStore


class WaitContractTests(TestCase):
    def test_operation_max_wait_accepts_only_nonnegative_integer_seconds(self):
        op = cut(JOB, 1)["processes"]["operations"][-1]
        for value in (-1, 1.5, True, None, "1"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                validate("operation", dict(op, parameters={"max_wait_s": value}))
        for value in (0, 1, 75):
            validate("operation", dict(op, parameters={"max_wait_s": value}))
        entry = CONSTRAINT_COVERAGE["max_wait_s"]
        self.assertEqual(entry.maturity, "L5")
        self.assertEqual(tuple(entry.stages[s] for s in STAGES), ("SUPPORTED",) * 6)

    def test_twin_emits_expiry_under_disturbance_and_accepts_exact_boundary(self):
        for strategy in (JOB, FLOW):
            view = cut(strategy, 1)
            view["processes"]["operations"][0]["min_lag_s"] = 75
            view["processes"]["operations"][1]["parameters"]["max_wait_s"] = 75
            plain = RunStore().create(view, [])
            disturbed = RunStore().create(view, [], assumptions={"ad_hoc_unavailable_windows": [
                {"resource_id": "machine-finish", "starts_at": stamp(view, 0), "ends_at": stamp(view, 200)}]})
            for track in ("baseline", "candidate"):
                with self.subTest(strategy=strategy, track=track):
                    a, b = sorted(plain["tracks"][track]["operations"], key=lambda t: t["start_s"])
                    self.assertEqual(b["start_s"] - a["end_s"], 75)
                    self.assertEqual(plain["tracks"][track]["violations"], [])
                    violations = [v for v in disturbed["tracks"][track]["violations"] if v["rule"] == "max_wait_s"]
                    self.assertEqual(len(violations), 1)
                    self.assertEqual(violations[0]["wait_s"], 140)
                    self.assertEqual(violations[0]["max_wait_s"], 75)
                    self.assertEqual(violations[0]["unit_id"], b["unit_id"])
                    self.assertEqual(violations[0]["predecessor_instance_id"], a["operation_instance_id"])

    def test_buffer_transfers_without_declared_dag_edges_still_expire(self):
        view = cut(JOB, 1)
        second = view["processes"]["operations"][1]
        second.update(predecessor_ids=[], parameters={"max_wait_s": 0})
        view["buffers"][0]["min_lag_s"] = 2
        result = RunStore().create(view, [])
        failures = result["tracks"]["candidate"]["violations"]
        self.assertTrue(any(v.get("wait_s") == 2 and v["rule"] == "max_wait_s" for v in failures))

    def test_open_stock_without_an_upstream_completion_reports_an_uncheckable_wait(self):
        view = disrupted_cell()
        view["processes"]["operations"][-1]["parameters"]["max_wait_s"] = 5000
        result = RunStore().create(view, [])
        failures = result["tracks"]["candidate"]["violations"]
        self.assertTrue(any(v.get("reason") == "missing_predecessor_completion" and v["unit_id"] == "opening"
                            for v in failures))
