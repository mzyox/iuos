"""Restoration may wait for a FUXA poll without repeating controller operations."""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock, call, patch

from deploy.bootstrap import seed_ot
from iuos.domain import ControlSnapshot, OperationalState, TelemetrySample


class RestorationPoints(TestCase):
    def setUp(self):
        ids = tuple(seed_ot.devices())
        fields = seed_ot.SCENARIO["telemetry_tags"]
        endpoint = seed_ot.SCENARIO["control"]["fuxa_endpoint"]
        devices = {}
        for index, rid in enumerate(ids):
            tags = {name: dict(name=name, address=str(index * len(fields) + i))
                    for i, name in enumerate(fields, 1)}
            devices[seed_ot._device(rid)] = dict(enabled=True, property=dict(address=endpoint), tags=tags)
        self.scada, self.plc = Mock(), Mock()
        self.scada.request.return_value = dict(devices=devices)
        registers = dict.fromkeys(map(str, range(len(ids) * len(fields))), 0)
        self.plc.read_control.return_value = tuple(ControlSnapshot(r, "v1", "", registers, ids) for r in ids)
        self.plc._program.status.return_value = "RUNNING"
        self.enterContext(patch.object(seed_ot, "_baseline", return_value=self.plc._program.snapshot.return_value))
        self.sleep = self.enterContext(patch.object(seed_ot, "sleep"))
        metrics = dict(spindle_temp_c=0, alarm_code=0, power_kw=0)
        self.fresh = tuple(TelemetrySample(r, "2026-12-04T13:30:00Z", OperationalState.IDLE, metrics) for r in ids)
        self.empty = TelemetrySample(ids[0], "", OperationalState.STOPPED, {"stale": True})
        self.stale = (self.empty, *self.fresh[1:])
        self.scada.read_telemetry.return_value = self.stale

    def test_restoration_retries_only_telemetry_until_fresh(self):
        self.scada.read_telemetry.side_effect = [self.stale, self.fresh]
        self.assertEqual(seed_ot.check_points(self.scada, self.plc, restoring=True), "v1")
        self.assertEqual(self.scada.mock_calls, [call.request("GET", "/api/project"),
                                                call.read_telemetry(), call.read_telemetry()])
        self.plc.read_control.assert_called_once_with()
        self.plc._program.upload.assert_not_called()
        self.sleep.assert_called_once()

    def test_preflight_rejects_stale_immediately(self):
        with self.assertRaisesRegex(ValueError, "Unexpected SCADA"):
            seed_ot.check_points(self.scada, self.plc)
        self.sleep.assert_not_called()

    def test_expired_idle_frame_requires_a_fresh_poll(self):
        row = self.fresh[0]
        expired = replace(row, measurements=dict(row.measurements, stale=True))
        self.scada.read_telemetry.side_effect = [(expired, *self.fresh[1:]), self.fresh]
        self.assertEqual(seed_ot.check_points(self.scada, self.plc, restoring=True), "v1")
        self.sleep.assert_called_once()

    def test_fault_on_next_poll_aborts_without_another_retry(self):
        active = replace(self.fresh[0], state=OperationalState.RUNNING)
        self.scada.read_telemetry.side_effect = [self.stale, (active, *self.fresh[1:]), self.fresh]
        with self.assertRaisesRegex(ValueError, "Unexpected SCADA"):
            seed_ot.check_points(self.scada, self.plc, restoring=True)
        self.sleep.assert_called_once()

    def test_stale_does_not_hide_faults_or_missing_resources(self):
        row = self.fresh[1]
        for frame in (self.stale[:-1], (self.empty, replace(row, state=OperationalState.STOPPED), *self.fresh[2:]),
                      (self.empty, replace(row, measurements={"stale": True, "alarm_code": 1}), *self.fresh[2:])):
            with self.subTest(frame=frame), self.assertRaises(ValueError):
                self.scada.read_telemetry.return_value = frame
                seed_ot.check_points(self.scada, self.plc, restoring=True)
        self.sleep.assert_not_called()

    def test_runtime_mismatch_never_waits(self):
        self.plc._program.status.return_value = "STOPPED"
        with self.assertRaisesRegex(ValueError, "runtime mismatch"):
            seed_ot.check_points(self.scada, self.plc, restoring=True)
        self.sleep.assert_not_called()

    def test_persistent_stale_times_out(self):
        with patch.object(seed_ot, "monotonic", side_effect=[0, 0, 60]), self.assertRaisesRegex(TimeoutError, "FUXA"):
            seed_ot.check_points(self.scada, self.plc, restoring=True)
        self.scada.read_telemetry.assert_called_once_with()
