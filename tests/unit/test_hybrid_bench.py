"""Tests for the independent hybrid scale group without starting any benchmark sweeps."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from scripts.bench_hybrid_cases import MODES, PILOT, SEEDS, SHAPES, TIERS, hybrid_case
from scripts.bench_hybrid_solver import _slices, checkpoint, read_sample, sample
from scripts.bench_hybrid_stats import MEASURES, PHASES, calibrate, evaluate, matrix, validate_pairs


class HybridBenchTests(TestCase):
    def test_counting_and_reproducible_long_wide_cases(self):
        self.assertEqual(len(list(matrix(SEEDS))), 360)
        for size in TIERS:
            for shape in SHAPES:
                wire, factors = hybrid_case(size, shape, 101)
                self.assertEqual((wire, factors), hybrid_case(size, shape, 101))
                self.assertEqual(len(wire["units"]), 10 if shape == "long" else size//2)
                self.assertEqual(sum(len(u["route"]) for u in wire["units"]), size)
                self.assertEqual(factors["width"] * factors["depth"], size)

    def test_actual_pair_checks_both_proofs_and_reports_per_mode_bounds(self):
        rows = [sample(100, "long", 101, mode) for mode in MODES]
        validate_pairs(rows, [(100, "long", 101, mode) for mode in MODES])
        for row in rows:
            self.assertTrue(row["verified"] and row["replayed"], row)
            self.assertGreater(row["peak_working_set_bytes"], 0)
            self.assertEqual(row["has_global_bound"], row["mode"] == "exact")
        for fields in (dict(case_digest="mismatch"), dict(has_global_bound=True), dict(gap_pct=0), dict(status="OPTIMAL")):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                validate_pairs([rows[0], dict(rows[1], **fields)], [(100, "long", 101, m) for m in MODES])

    def test_resumable_slice_is_bound_to_content_and_run(self):
        with TemporaryDirectory(dir=Path(__file__).parent) as folder:
            path = Path(folder) / "slice.json"
            row = {"operations": 100}
            checkpoint(path, "run", row)
            self.assertEqual(read_sample(path, "run"), row)
            with self.assertRaises(ValueError):
                read_sample(path, "other")
            path.write_text(path.read_text().replace("100", "300"))
            with self.assertRaises(ValueError):
                read_sample(path, "run")

    def test_unknown_cannot_win_and_slow_or_unproved_samples_remain_visible(self):
        pilot, runs = _mock_rows(PILOT), _mock_rows(SEEDS)
        self.assertTrue(evaluate(runs, pilot)["passed"])
        with self.assertRaises(ValueError):
            evaluate(runs[:-1], pilot)
        with self.assertRaises(ValueError):
            evaluate([runs[0], *runs[1:], runs[0]], pilot)
        uncertain = [dict(row, status="UNKNOWN", verified=False, replayed=False, feasible=False, makespan_s=None,
                          has_global_bound=False, best_bound=None, gap_pct=None, total_ms=0) for row in runs]
        result = evaluate(uncertain, pilot)
        self.assertFalse(result["passed"])
        self.assertEqual(len(result["failures"]), 12)
        with self.assertRaises(ValueError):
            calibrate(uncertain[:len(pilot)])
        runs[0].update(replayed=False)
        runs[2].update(peak_working_set_bytes=3, process_high_water_bytes=3)
        runs[4].update(total_ms=9000)
        runs[6].update(total_ms=9000)
        result = evaluate(runs, pilot)
        self.assertEqual({item[1] for item in result["failures"]},
                         {"invalid_evidence_or_fixture", "p95_total_ms", "max_working_set_bytes"})

    def test_shards_keep_pairs_together_and_resume_without_recomputation(self):
        def run(n, shape, seed, mode):
            return next(r for r in _mock_rows([seed]) if (n, shape, mode) == (r["operations"], r["shape"], r["mode"]))

        with TemporaryDirectory(dir=Path(__file__).parent) as folder, patch(
                "scripts.bench_hybrid_solver.sample", side_effect=run) as solver, patch("builtins.print"):
            root = Path(folder)
            self.assertIsNone(_slices(root, "id", [101], True, limit=3))
            for shard in range(2):
                _slices(root, "id", [101], True, shard=shard, shards=2)
            rows = _slices(root, "id", [101], False)
            validate_pairs(rows, matrix([101]))
            self.assertEqual(solver.call_count, 12)


def _mock_rows(seeds):
    rows = []
    for n, shape, seed, mode in matrix(seeds):
        exact = mode == "exact"
        rows.append(dict.fromkeys((*MEASURES, *PHASES), 1) | dict(
            operations=n, shape=shape, mode=mode, seed=seed, case_digest=f"{n}-{shape}-{seed}",
            verified=True, replayed=True, feasible=True, workers=1, budget_s=5, makespan_s=10,
            has_global_bound=exact, best_bound=10 if exact else None, gap_pct=0 if exact else None,
            status="OPTIMAL" if exact else "FEASIBLE", cert_id="cert", smt_status="UNSAT",
            observed_visits=n, replay_category="equivalent", factors=dict(width=n//2, depth=2),
            process_high_water_bytes=1))
    return rows
