"""Compare unit-seconds over the same elapsed time on both simulation tracks."""

from unittest import TestCase

from tests.contract.test_twin_simulation import allocation, stamp
from tests.fakes.twin_planning import view_for
from twin_hub.simulation import RunStore


class WipComparison(TestCase):
    def setUp(self):
        self.store = RunStore()
        self.view = view_for("discrete_job_shop")
        self.view["buffers"][0]["min_lag_s"] = 0
        self.view["plant"]["horizon_s"] = 200
        self.late = [allocation(self.view, "VIN-02", "form", "machine-form", 120)]
        self.delay = dict(ad_hoc_unavailable_windows=[
            dict(resource_id="machine-finish", starts_at=stamp(self.view, 180), ends_at=stamp(self.view, 190))
        ])

    def test_longer_wip_duration_worsens_despite_later_completion(self):
        run = self.store.create(self.view, self.late, self.delay)
        self.assertEqual(run["timeline"]["end_s"], 250)
        metrics = run["metrics"]
        self.assertEqual(metrics["baseline"]["wip"], dict(average_units=120 / 250, peak_units=1))
        self.assertEqual(metrics["candidate"]["wip"], dict(average_units=130 / 250, peak_units=1))
        self.assertAlmostEqual(metrics["delta"]["wip"]["average_units"], 10 / 250)
        self.assertEqual(run["improvement_direction"]["wip"]["average_units"], "worsened")
        for track, span, throughput in (("baseline", 120, 1), ("candidate", 250, 0)):
            self.assertEqual(metrics[track]["makespan_s"], span)
            self.assertEqual(metrics[track]["throughput_units"], throughput)
            self.assertEqual(self.store.frame(run["run_id"], offset_s=250)[track]["metrics"], metrics[track])

    def test_playback_extends_idle_time_for_the_shorter_candidate(self):
        self.view["schedules"] = self.late
        run = self.store.create(self.view, [])
        self.assertEqual(run["improvement_direction"]["wip"]["average_units"], "unchanged")
        for offset in (200, 220, 240):
            frame = self.store.frame(run["run_id"], offset_s=offset)
            self.assertEqual(frame["candidate"]["metrics"]["wip"]["average_units"], 120 / offset)
            self.assertEqual(frame["baseline"]["metrics"]["wip"]["average_units"], (offset - 120) / offset)
            self.assertEqual(frame["candidate"]["current_wip"], 0)
            self.assertEqual(frame["candidate"]["metrics"]["utilization"], run["metrics"]["candidate"]["utilization"])
