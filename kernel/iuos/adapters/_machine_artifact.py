"""Compute a stable compiler identity and check the exact files carried in the upload."""
from hashlib import sha256
from io import BytesIO
import json
import re
from pathlib import Path
from zipfile import ZipFile, BadZipFile

from iuos.domain import sha256_hex
from ._openplc_program import verify_unmapped_package
from .http_client import OptimisticLockError


_IDLE = "PROGRAM IdleCell\nVAR\n    Idle : BOOL;\nEND_VAR\nIdle := TRUE;\nEND_PROGRAM\n"


def check_idle(client, headers, source, prior):
    if source != _IDLE or client.status(headers) != "RUNNING":
        raise OptimisticLockError("Mapped upload requires the known running idle project")
    verify_unmapped_package(client, source, prior)


def mapped_source(source):
    tokens = re.sub(r"/\*.*?\*/|\(\*.*?\*\)|//[^\r\n]*|'(?:\$.|[^'$])*'", " ", source, flags=re.S)
    return bool(re.search(r"\bAT\s+%[QMI]", tokens, re.I))


def _image(source, config, prior):
    image = json.loads(config)
    layout = image["buffer_mapping"]
    counts = layout["coils"]
    bits = re.findall(r"^    [a-zA-Z]+ AT %(MX|QX)([0-9]+)\.([0-7]) : BOOL;$", source, re.M)
    words = re.findall(r"^    [a-zA-Z]+ AT %MW([0-9]+) : U?INT;$", source, re.M)
    programs = len(re.findall(r"^PROGRAM IUOS_[0-9a-f]{24}$", source, re.M))
    if (not programs or len(bits) != programs*10 or len(words) != programs*2
            or len(set(bits)) != len(bits) or len(set(words)) != len(words)):
        raise ValueError("Incomplete or conflicting controller image")
    required = {k: max(int(i)*8 + int(bit)+1 for kind, i, bit in bits if kind == k) for k in ("QX", "MX")}
    for kind, name in (("QX", "qx_bits"), ("MX", "mx_bits")):
        n = counts[name]
        if type(n) is not int or n % 8 or n < required[kind]:
            raise ValueError("Insufficient mapped coil capacity")
    mw = layout["holding_registers"]["mw_count"]
    if type(mw) is not int or mw <= max(map(int, words)):
        raise ValueError("Insufficient mapped word capacity")
    if prior is not None:
        with ZipFile(BytesIO(prior)) as z:
            expected = json.loads(z.read("conf/modbus_slave.json"))
        old = expected["buffer_mapping"]
        for key, size in required.items():
            name = key.lower() + "_bits"
            old["coils"][name] = 8*((max(old["coils"][name], size)+7)//8)
        registers = old["holding_registers"]
        registers["mw_count"] = max(registers["mw_count"], max(map(int, words))+1)
        if sha256_hex(image) != sha256_hex(expected):
            raise ValueError("Unexpected controller configuration change")
    return programs


def _scan_task(configuration, programs):
    target = f'tasks_storage[0] = TaskInstance("TASK0", 20000000LL, 0, &task_programs_storage[0], {programs});'
    if len(re.findall(rb"\bTaskInstance\s*\(", configuration)) != 1 or target.encode() not in configuration:
        raise ValueError("Expected one 20 ms task containing the complete program group")


def _toolchain(command):
    if not command or len(command) != 3:
        raise ValueError("A fixed STruC++ compiler command is required")
    pack, root = Path(command[1]), Path(command[2])
    version = json.loads((root / "package.json").read_bytes())["version"]
    if pack.name != "compile_openplc.py" or version != "0.7.0":
        raise ValueError("Unsupported controller build profile")
    files = [pack, pack.with_name("strucpp_emit.mjs")]
    for folder in ("dist", "src/runtime/include"):
        files.extend(sorted(p for p in (root/folder).rglob("*") if p.is_file()))
    return version, sha256_hex([(p.relative_to(root).as_posix() if p.is_relative_to(root) else p.name,
                                 sha256(p.read_bytes()).hexdigest()) for p in files])


def machine_artifact(command, source, package, *, prior=None):
    version, fingerprint = _toolchain(command)
    try:
        with ZipFile(BytesIO(package)) as z:
            if len(z.namelist()) != len(set(z.namelist())) or z.read("program.st") != source.encode():
                raise ValueError("Mismatched Structured Text or duplicate package member")
            config = z.read("conf/modbus_slave.json")
            _scan_task(z.read("configuration.cpp"), _image(source, config, prior))
    except (BadZipFile, KeyError, TypeError) as exc:
        raise ValueError("Incomplete controller artifact") from exc
    return dict(compiler="STruC++", version=version, scan_ms=20, toolchain_sha256=fingerprint,
                st_sha256=sha256(source.encode()).hexdigest(), package_sha256=sha256(package).hexdigest(),
                config_sha256=sha256(config).hexdigest())
