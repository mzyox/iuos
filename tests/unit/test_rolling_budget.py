"""A large first-solution search must not restart from scratch to reserve an LNS window."""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from iuos.engine._rolling_search import SearchOptions, search_pass


class RollingBudget(TestCase):
    def test_initial_search_keeps_budget_when_no_incumbent_exists(self):
        options = SearchOptions({}, True, True)
        frame = SimpleNamespace(options=options, refine=True)
        cp = SimpleNamespace(UNKNOWN=0, FEASIBLE=1, OPTIMAL=2)
        trial = SimpleNamespace(best_objective_bound=0, wall_time=9)
        with patch("iuos.engine._lns_search.refine", return_value=trial) as refine:
            def run(_, model, seconds):
                return trial, cp.FEASIBLE if seconds >= 9 else cp.UNKNOWN
            result = search_pass(run, cp, None, 10, [1], frame, first=True)
            self.assertEqual(result[1], cp.FEASIBLE)
            self.assertEqual(options.calls, 1)
            refine.assert_called_once()
