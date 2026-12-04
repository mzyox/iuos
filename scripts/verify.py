"""Run the repository architecture and test gates in order."""

import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4


def run_step(label, command, root, env):
    print(f"==> {label}", flush=True)
    try:
        subprocess.run(command, cwd=root, env=env, check=True)
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"Verification failed during {label} (exit {exc.returncode}).") from exc
    except OSError as exc:
        raise SystemExit(f"Verification failed during {label} ({exc}).") from exc


def python_environment(root):
    env = os.environ.copy()
    paths = [str(root / "kernel"), str(root)]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_python_tests(suite, root, env):
    command = [sys.executable, "-m", "unittest", "discover", "-s", f"tests/{suite}", "-p", "test_*.py", "-v"]
    run_step(f"Python {suite} tests", command, root, env)


def run_gates(root, env):
    from build_ring0 import DLL_PATH, offline_cargo, release_build_command

    run_step("Architecture guard", [sys.executable, "scripts/arch_guard.py"], root, env)
    cargo, cargo_env = offline_cargo(root)
    dll = root / DLL_PATH
    if os.name == "nt" and dll.is_file():
        # The workstation can hold the primary DLL open. Build and load our own artifact.
        target = root / ".tmp" / "verify-rust-target"
        cargo_env["CARGO_TARGET_DIR"] = str(target)
        dll = target / "release" / dll.name
    run_step("Rust Ring-0 release build", release_build_command(cargo), root, cargo_env)
    if not dll.is_file():
        raise SystemExit(f"Verification failed because the Ring-0 build did not produce {DLL_PATH}.")
    run_step("Rust workspace tests", [cargo, "test", "--workspace", "--locked", "--offline"], root, cargo_env)
    env["IUOS_RING0_DLL"] = str(dll)
    run_python_tests("unit", root, env)
    run_python_tests("contract", root, env)
    if (root / "desktop" / "ui" / "test_ui.mjs").is_file():
        run_step("Build desktop cockpit", ["node", "desktop/ui/build.mjs"], root, env)
        run_step("Desktop UI tests", ["node", "--test", "desktop/ui/test_ui.mjs"], root, env)
    if env.get("IUOS_RUN_SOUTHBOUND_CONFORMANCE") == "1":
        run_step("Native southbound conformance",
                 [sys.executable, "-m", "unittest", "tests.integration.test_native_southbound_conformance", "-v"],
                 root, env)

    if env.get("IUOS_RUN_TWIN_T2_E2E") == "1":
        run_step("Native twin T2 end-to-end",
                 [sys.executable, "-m", "unittest", "tests.integration.test_native_twin_t2_e2e", "-v"], root, env)

    if env.get("IUOS_RUN_TWIN_T4_E2E") == "1":
        run_step("Native twin T4 closed loop",
                 [sys.executable, "-m", "unittest", "tests.integration.test_native_twin_closed_loop", "-v"], root, env)
    if env.get("IUOS_RUN_V11_READS") == "1":
        run_step("Native v1.1 read contracts and restoration",
                 [sys.executable, "-m", "unittest", "-v", "-f", "tests.integration.test_native_v11_reads"], root, env)

    for flag, label, suites in (
        ("IUOS_RUN_ISOLATED_MES_BINDING", "Isolated ERP assembly binding", ("test_native_mes_binding",)),
        ("IUOS_RUN_ISOLATED_SRE", "Isolated ERP work-order stock reservation", ("test_native_sre",)),
        ("IUOS_RUN_ISOLATED_PREREQ_STATION", "Two-decision workstation and isolated ERP recovery",
         ("test_prereq_station", "test_native_prereq_station")),
        ("IUOS_RUN_NATIVE_MACHINE", "Validation-only bounded PLC deployment and restoration", ("test_native_machine",)),
    ):
        if env.get(flag) == "1":
            run_step(label, [sys.executable, "-m", "unittest", "-v", "-f",
                             *["tests.integration." + module for module in suites]], root, env)
    if all(env.get(k) == "1" for k in ("IUOS_RUN_ISOLATED_PREREQ_STATION", "IUOS_RUN_NATIVE_MACHINE")):
        run_step("Isolated two-ticket ERP, APS and PLC chain",
                 [sys.executable, "-m", "unittest", "-v", "-f", "tests.integration.test_native_joint_machine"],
                 root, env)


def main() -> int:
    sys.dont_write_bytecode = True
    root = Path(__file__).resolve().parents[1]
    env = python_environment(root)
    if env.get("IUOS_RUN_TWIN_T4_E2E") == "1":
        from twin_sla_report import write_report
        verification_id = env["IUOS_T4_VERIFICATION_ID"] = uuid4().hex
        try:
            run_gates(root, env)
        except (SystemExit, KeyboardInterrupt) as exc:
            write_report(root, verification_id, str(exc) or "Verification interrupted")
            raise
        if not write_report(root, verification_id)["all_slas_passed"]:
            raise SystemExit("T4 SLA gate failed. See .tmp/t4/sla_report.json.")
    else:
        run_gates(root, env)

    print("Verification passed.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
