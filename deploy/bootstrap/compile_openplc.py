"""Build an OpenPLC Runtime v4 ZIP from IEC Structured Text with STruC++."""

import argparse
import json
import re
from pathlib import Path
from shutil import copyfile, rmtree
import subprocess
import sys
from uuid import uuid4
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile, ZipInfo


MODBUS_CONFIG = "conf/modbus_slave.json"
DEFAULT_MODBUS = {
    "network_configuration": {"host": "0.0.0.0", "port": 502},
    "buffer_mapping": {
        "holding_registers": {"qw_count": 2, "mw_count": 6, "md_count": 0, "ml_count": 0},
        "coils": {"qx_bits": 1, "mx_bits": 3},
        "discrete_inputs": {"ix_bits": 0},
        "input_registers": {"iw_count": 0},
    },
}


def modbus_config(prior_path):
    if prior_path.is_file() and prior_path.stat().st_size:
        with ZipFile(prior_path) as prior:
            if MODBUS_CONFIG in prior.namelist():
                return prior.read(MODBUS_CONFIG)
    return json.dumps(DEFAULT_MODBUS).encode("utf-8")


def mapped_config(source, prior):
    """Size the virtual image for the generated mapped IUOS group only."""
    if not re.match(r"PROGRAM IUOS_[0-9a-f]{24}\nVAR\n    MachineReady AT %MX", source):
        return prior
    bits = re.findall(r"^    \w+ AT %(MX|QX)([0-9]+)\.[0-7] : BOOL;$", source, re.M)
    words = re.findall(r"^    \w+ AT %MW([0-9]+) : U?INT;$", source, re.M)
    config = json.loads(prior)
    mapping = config["buffer_mapping"]
    coils, holding = mapping["coils"], mapping["holding_registers"]
    for kind, key in (("MX", "mx_bits"), ("QX", "qx_bits")):
        required = max(int(i)+1 for k, i in bits if k == kind)
        old = coils[key]
        if type(old) is not int or old < 0:
            raise ValueError("Invalid prior coil count")
        coils[key] = 8 * max((old+7)//8, required)
    old = holding["mw_count"]
    if type(old) is not int or old < 0:
        raise ValueError("Invalid prior word count")
    holding["mw_count"] = max(old, max(map(int, words))+1)
    return json.dumps(config, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compile_bundle(compiler_dir, source_path, prior_path, output_path):
    emitter = Path(__file__).with_name("strucpp_emit.mjs")
    config = mapped_config(source_path.read_text(encoding="utf-8"), modbus_config(prior_path))
    work = output_path.parent / f"iuos-plc-{uuid4().hex}"
    work.mkdir()
    try:
        bundle = work / "bundle"
        (bundle / "conf").mkdir(parents=True)
        modbus_file = bundle / MODBUS_CONFIG
        modbus_file.write_bytes(config)
        subprocess.run(["node", str(emitter), str(compiler_dir), str(source_path), str(bundle), str(modbus_file)],
                       check=True, timeout=180, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        copyfile(source_path, bundle / "program.st")
        candidate = work / "program.zip"
        with ZipFile(candidate, "w", ZIP_DEFLATED) as package:
            for file in sorted(bundle.rglob("*")):
                if file.is_file():
                    member = ZipInfo(file.relative_to(bundle).as_posix())
                    package.writestr(member, file.read_bytes(), compress_type=ZIP_DEFLATED)
        candidate.replace(output_path)
    finally:
        rmtree(work)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("compiler_dir", "source_path", "prior_zip_path", "output_zip_path"):
        parser.add_argument(arg, type=Path)
    paths = parser.parse_args()
    try:
        compile_bundle(paths.compiler_dir, paths.source_path, paths.prior_zip_path, paths.output_zip_path)
    except (OSError, BadZipFile, subprocess.SubprocessError) as exc:
        print(f"OpenPLC bundle build failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
