"""Deterministic source and bounded proof checks for the opt-in scan controller."""

from copy import deepcopy
from unittest import TestCase

from iuos.engine.st_machine import generate_machine, minimum_bound, validate_group, validate_spec
from tests.fakes.machine_fixture import machine_spec


from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch
from zipfile import ZipFile
import json
import re

import z3

from deploy.bootstrap.compile_openplc import compile_bundle, MODBUS_CONFIG, DEFAULT_MODBUS
from iuos.engine import _st_bmc
from iuos.engine._st_properties import concrete
from iuos.engine._st_scan import parse
from iuos.engine.st_codegen import split_plc_programs
from iuos.engine.st_machine import prove_machine, replay_trace


class MachineSourceTests(TestCase):
    def test_mapped_image_grows_by_highest_index_without_shrinking(self):
        from deploy.bootstrap.compile_openplc import mapped_config
        source = generate_machine(machine_spec())
        prior = deepcopy(DEFAULT_MODBUS)
        prior["buffer_mapping"]["coils"].update(qx_bits=33)
        blob = json.dumps(prior, indent=2).encode()
        self.assertEqual(mapped_config("PROGRAM Idle\n(* StartCycle AT %QX8.0 : BOOL; *)\nEND_PROGRAM\n", blob), blob)
        sparse = source.replace("%MX0.0", "%MX3.7").replace("%MW1", "%MW18")
        cfg = json.loads(mapped_config(sparse, blob))
        prior["buffer_mapping"]["coils"].update(qx_bits=40, mx_bits=32)
        prior["buffer_mapping"]["holding_registers"].update(mw_count=19)
        self.assertEqual(cfg, prior)
        self.assertEqual(mapped_config(sparse, blob), mapped_config(sparse, json.dumps(DEFAULT_MODBUS | prior).encode()))

    def test_deterministic_mapping_and_scan_rounding(self):
        spec = machine_spec()
        spec["load_ms"] = 21
        before = deepcopy(spec)
        source = generate_machine(spec)
        self.assertEqual(spec, before)
        self.assertEqual(source, generate_machine(dict(reversed(list(spec.items())))))
        self.assertIn("LoadPT : UINT := 40;", source)
        self.assertIn("StartCycle AT %QX0.1 : BOOL;", source)
        self.assertEqual(minimum_bound(spec), 13)

    def test_shared_controller_requires_complete_and_disjoint_maps(self):
        resources = ["a", "b"]
        a, b = [machine_spec(r, resources) for r in resources]
        validate_group([a, b])
        for wire in ([a], [a, a], [a, dict(b, outputs=a["outputs"])]):
            with self.assertRaises(ValueError):
                validate_group(wire)

    def test_unknown_channels_timing_and_initial_state_rejected(self):
        for change in (dict(extra=True), dict(scan_ms=10), dict(run_ms=True), dict(load_ms=0),
                       dict(unload_ms=4000), dict(initial="RUN"), dict(version="unknown"),
                       dict(inputs={}), dict(outputs={}), dict(stale_ms=0), dict(max_temp_deci_c=32768)):
            with self.assertRaises(ValueError):
                validate_spec(dict(machine_spec(), **change))
        for value in ("%MX0.8", "", "%QX0.1", "%MX0.1", "%MX00.0", "%MX2.0;"):
            spec = machine_spec()
            spec["inputs"]["MachineReady"]["source"] = value
            with self.assertRaises(ValueError):
                validate_spec(spec)

DEFECTS = (
    ("mutual_exclusion", "LoadCmd := (Phase = 1);", "LoadCmd := (Phase = 1) OR (Phase = 2);", False),
    ("overtemperature", "TempDeciC < 780", "TempDeciC <= 780", False),
    ("offline", " AND Connected", " AND TRUE", False),
    ("stale", "AgeMs < 500", "AgeMs <= 500", False),
    ("standby_stop", " AND NOT Standby", " AND TRUE", False),
    ("reset_interlocks", " AND NOT Reset", " AND TRUE", False),
    ("ton_boundary", "(LoadET >= LoadPT)", "(LoadET >= 20)", False),
    ("standby_stop", "Allowed := FALSE", "Allowed := TRUE", True),
    ("ton_boundary", "LoadPT : UINT := 40", "LoadPT : UINT := 20", True),
    ("transition", "Previous := Demand;", "Previous := FALSE;", False),
    ("output_mapping", "UnloadCmd := (Phase = 3);", "UnloadCmd := FALSE;", False),
)
ROOT = Path(__file__).resolve().parents[2]
COMPILER = ROOT / ".tmp/native/strucpp"


def _sources(defects):
    ids = [f"unit-{i:02}" for i in range(len(defects))]
    specs = validate_group([machine_spec(r, ids) for r in ids])
    for spec, (prop, old, new, standby) in zip(specs, defects, strict=True):
        base = generate_machine(spec, standby=standby)
        if old and base.count(old) != 1:
            raise ValueError("Expected an exact mutation site")
        yield spec, prop, standby, base.replace(old, new)


def _package(work, programs):
    config = deepcopy(DEFAULT_MODBUS)
    config["buffer_mapping"]["coils"].update(mx_bits=3, qx_bits=1)
    config["buffer_mapping"]["holding_registers"].update(mw_count=12)
    source, prior, output = (work/name for name in ("input.st", "prior.zip", "final.zip"))
    source.write_bytes("".join(programs).encode())
    with ZipFile(prior, "w") as archive:
        archive.writestr(MODBUS_CONFIG, json.dumps(config))
    compile_bundle(COMPILER, source, prior, output)
    return output


class MachineProofTests(TestCase):
    def test_proofs_are_bounded_and_reachable(self):
        spec = machine_spec()
        for name in ("Connected", "StopOk", "Request", "Reset"):
            spec["inputs"][name]["polarity"] = "active_low"
        for standby in (True, False):
            report = prove_machine(z3, generate_machine(spec, standby=standby), spec, standby=standby)
            self.assertTrue(report["verified"], report["status"])
            self.assertEqual(report["bound_k"], 13)
            self.assertEqual(report["assumptions_status"], "SAT")
            self.assertEqual(report["reachability"], "SAT")
            self.assertEqual(set(report["properties"].values()), {"UNSAT"})
            self.assertIn("不替代 IEC 61508 / ISO 13849 功能安全评审", report["scope"])

    def test_scan_order_cold_edge_pt_and_restart(self):
        spec = machine_spec()
        inputs = dict(MachineReady=True, InterlockOk=True, StopOk=True, Connected=True, Reset=False,
                      Standby=False, Request=True, TempDeciC=-10, AgeMs=0)
        rows = [inputs, dict(inputs, Request=False)] + [inputs]*14
        trace = concrete(parse(generate_machine(spec), spec), spec, False, rows)
        self.assertEqual([r["phase"] for r in trace], [0, 0, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 0, 0, 0, 0])
        self.assertEqual([r["timers"]["Load"]["ET"] for r in trace[3:7]], [0, 20, 40, 0])
        rows[5] = dict(inputs, Reset=True)
        trace = concrete(parse(generate_machine(spec), spec), spec, False, rows)
        self.assertTrue(all(r["phase"] == 0 and r["timers"]["Load"]["ET"] == 0 for r in trace[5:]))

    def test_fail_closed_unsupported_vacuous_and_unknown(self):
        spec = machine_spec()
        source = generate_machine(spec)
        for extra in (dict(bound_k=12), dict(bound_k=65), dict(bound_k=True), dict(timeout_ms=0)):
            self.assertFalse(prove_machine(z3, source, spec, **extra)["verified"])
        for bad in (source + "(* extra *)", source.replace("END_PROGRAM", "LoadCmd := TRUE;\nEND_PROGRAM"),
                    source.replace("Phase : UINT := 0", "Phase : UINT := 1"),
                    source.replace("LoadET + 20", "LoadET + 1"), source.replace("%MX0.0", "%MX2.0")):
            self.assertEqual(prove_machine(z3, bad, spec)["status"], "UNSUPPORTED")
        self.assertEqual(prove_machine(z3, source.replace("Allowed := TRUE", "Allowed := FALSE"), spec)["status"],
                         "UNREACHABLE")
        with patch.object(_st_bmc, "_check", return_value=("UNKNOWN", None)):
            self.assertEqual(prove_machine(z3, source, spec)["status"], "UNKNOWN")
        inputs = _st_bmc._inputs

        def contradiction(z, solver, k):
            solver.add(False)
            return inputs(z, solver, k)

        with patch.object(_st_bmc, "_inputs", side_effect=contradiction):
            self.assertEqual(prove_machine(z3, source, spec)["status"], "INCONSISTENT")

    def _witness(self, source, spec, prop, standby):
        report = prove_machine(z3, source, spec, standby=standby)
        self.assertFalse(report["verified"])
        self.assertEqual(report["status"], "SAT", report.get("reason"))
        self.assertEqual(report["properties"][prop], "SAT")
        trace = report["counterexamples"][prop]
        self.assertIn(prop, replay_trace(source, spec, trace, standby=standby))
        trace[0]["phase"] = 88
        with self.assertRaises(ValueError):
            replay_trace(source, spec, trace, standby=standby)

    def test_static_standby_still_requires_exact_timer_presets(self):
        spec = machine_spec()
        source = generate_machine(spec, standby=True).replace("LoadPT : UINT := 40", "LoadPT : UINT := 20")
        self._witness(source, spec, "ton_boundary", True)

    def test_each_injected_defect_has_a_replayable_counterexample(self):
        for spec, prop, standby, source in _sources(DEFECTS):
            with self.subTest(prop=prop, standby=standby):
                self._witness(source, spec, prop, standby)

    @skipUnless(which("node") and (COMPILER/"dist/index.js").exists(), "offline STruC++ assets required")
    def test_offline_final_zip_and_all_compilable_defects(self):
        for cases in ((("", "", "", False), ("", "", "", True)), DEFECTS):
            rows = list(_sources(cases))
            programs = [r[-1] for r in rows]
            with TemporaryDirectory(dir=Path(__file__).parent) as work:
                path = _package(Path(work), programs)
                original = path.read_bytes()
                self.assertEqual(original, _package(Path(work), programs).read_bytes())
                with ZipFile(path) as z:
                    self.assertIn(b'TaskInstance("TASK0", 20000000LL', z.read("configuration.cpp"))
                    mapping = json.loads(z.read(MODBUS_CONFIG))["buffer_mapping"]
                    self.assertEqual(mapping["coils"], {"mx_bits": 8*len(rows), "qx_bits": 8*len(rows)})
                    self.assertEqual(mapping["holding_registers"]["mw_count"], max(12, 2*len(rows)))
                    files = [f for f in z.namelist() if f.startswith("pou_IUOS_")]
                    self.assertEqual(len(files), len(rows))
                    indices = [int(i) for f in files for i in re.findall(rb"locatedVars\[(\d+)\]\.pointer", z.read(f))]
                    declared = re.findall(r"AT %([QM][WX]\d+(?:\.\d+)?)\b", "".join(programs))
                    self.assertEqual(len(declared), 12*len(rows))
                    linked = re.findall(r"AT %([QM][WX]\d+(?:\.\d+)?)\b", z.read("configuration.cpp").decode())
                    expected = [f"{k}{i}.{b}" for k in ("MX", "QX") for i in range(len(rows)) for b in range(8)]
                    expected.extend(f"MW{i}" for i in range(max(12, 2*len(rows))))
                    expected.extend(f"QW{i}" for i in range(mapping["holding_registers"]["qw_count"]))
                    self.assertCountEqual(linked, expected)
                    self.assertEqual(sorted(indices), list(range(len(expected))))
                    self.assertEqual(linked[:12*len(rows)], declared)
                    source = z.read("program.st").decode()
                blocks = split_plc_programs(source, [r[0]["resource_id"] for r in rows])
                for (_, text), (spec, prop, standby, expected) in zip(blocks, rows, strict=True):
                    self.assertEqual(text, expected)
                    if prop:
                        self._witness(text, spec, prop, standby)
                    else:
                        self.assertTrue(prove_machine(z3, text, spec, standby=standby)["verified"])
