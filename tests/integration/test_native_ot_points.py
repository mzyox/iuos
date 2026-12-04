"""Check every validation FUXA point against an independent FC03 project read."""

import os
from unittest import TestCase, skipUnless

from deploy.bootstrap import seed_ot


@skipUnless(os.getenv("IUOS_RUN_OT_POINTS") == "1", "requires local OT validation project")
class NativePointAlignment(TestCase):
    def test_fuxa_resumes_sampling_and_writing_after_project_restore(self):
        telemetry, control = seed_ot._ports()
        initial = seed_ot.seed_points()
        self.addCleanup(seed_ot.seed_points)
        client = control._program
        headers = client.authenticate()
        _, prior = client.snapshot(headers)
        source = "PROGRAM FixtureIdle\nVAR Idle : BOOL; END_VAR\nIdle := FALSE;\nEND_PROGRAM\n"
        client.upload(headers, source, client.compile(source, prior), True)
        self.assertEqual(seed_ot.seed_points(), initial)
        seed_ot.set_health(telemetry, seed_ot.devices()[0], spindle_temp_c=32)
        self.assertEqual(control.read_control()[0].registers["1"], 32)
        self.assertEqual(seed_ot.seed_points(), initial)

    def test_modbus_image_and_single_device_outage(self):
        telemetry, control = seed_ot._ports()
        expected = [0] * (len(seed_ot.devices()) * 4)
        initial = seed_ot.seed_points()
        self.addCleanup(seed_ot.seed_points)
        for index, station in enumerate(seed_ot.devices()):
            with self.subTest(station=station):
                values = [index % 2 + 1, 40 + index, 10 + index, 20 + index]
                seed_ot.set_health(telemetry, station, state=values[0], spindle_temp_c=values[1],
                                   alarm_code=values[2], power_kw=values[3])
                expected[4 * index:4 * index + 4] = values
                rows = control.read_control()
                for row in rows:
                    self.assertEqual(row.program_version, initial)
                    self.assertEqual(dict(row.registers), {str(i): v for i, v in enumerate(expected)})
        station = seed_ot.devices()[0]
        seed_ot.set_polling(telemetry, station, enabled=False)
        stale = {row.resource_id for row in telemetry.read_telemetry() if row.measurements.get("stale")}
        self.assertEqual(stale, {station})
        seed_ot.set_polling(telemetry, station, enabled=True)
        self.assertTrue(all(not row.measurements.get("stale") for row in telemetry.read_telemetry()))
        self.assertEqual(seed_ot.seed_points(), initial)
        self.assertEqual(seed_ot.check_points(), initial)
