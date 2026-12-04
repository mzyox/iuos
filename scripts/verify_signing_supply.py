"""Check the Ed25519 dependency supply offline. This never enables personnel approvals."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib

if __package__:
    from .build_ring0 import offline_cargo, release_build_command
else:
    from build_ring0 import offline_cargo, release_build_command


_REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def _toml(path):
    with path.open("rb") as stream:
        return tomllib.load(stream)


def _crate_record(folder, locked):
    manifest = _toml(folder / "Cargo.toml")["package"]
    label = f"{locked['name']}-{locked['version']}"
    hashes = json.loads((folder / ".cargo-checksum.json").read_bytes())
    if hashes["package"] != locked["checksum"] or len(locked["checksum"]) != 64:
        raise ValueError(f"Package checksum mismatch for {label}")
    files = hashes["files"]
    actual = set()
    for file in folder.rglob("*"):
        if file.is_symlink() or file.is_junction():
            raise ValueError(f"Unexpected link in {label}")
        if file.is_file() and file != folder / ".cargo-checksum.json":
            name = file.relative_to(folder).as_posix()
            if files.get(name) != digest(file):
                raise ValueError(f"File checksum mismatch for {label}/{name}")
            actual.add(name)
    if actual != set(files):
        raise ValueError(f"Incomplete checksum inventory for {label}")
    license_id = manifest.get("license") or manifest.get("license-file")
    if not license_id or any(manifest[key] != locked[key] for key in ("name", "version")):
        raise ValueError(f"Invalid identity or missing license for {label}")
    return {key: locked[key] for key in ("name", "version", "source", "checksum")} | {"license": license_id}


def inventory(root):
    config = root / ".cargo/config.toml"
    sources = _toml(config).get("source", {}) if config.is_file() else {}
    local = sources.get("crates-io", {}).get("replace-with")
    vendor = root / "vendor"
    if not local or sources.get(local) != {"directory": "vendor"} or not vendor.is_dir():
        raise ValueError("No workspace Cargo source replacement pointing at vendor/")
    packages = _toml(root / "Cargo.lock")["package"]
    ring = next(p for p in packages if p["name"] == "iuos-ring0" and "source" not in p)
    if "ed25519-dalek" not in ring.get("dependencies", []):
        raise ValueError("iuos-ring0 has no locked Ed25519 dependency")
    registry = [p for p in packages if "source" in p]
    if not any((p["name"], p["version"]) == ("ed25519-dalek", "2.2.0") for p in registry):
        raise ValueError("Missing locked ed25519-dalek 2.2.0")
    if any(pkg["source"] != _REGISTRY for pkg in registry):
        raise ValueError("Unexpected registry source")
    folders = {f"{p['name']}-{p['version']}": p for p in registry}
    if vendor.is_symlink() or vendor.is_junction() or set(folders) != {f.name for f in vendor.iterdir()}:
        raise ValueError("Expected exact versioned cargo vendor inventory")
    if any(f.is_symlink() or f.is_junction() for f in vendor.iterdir()):
        raise ValueError("Unexpected link in vendor")
    return [_crate_record(vendor / name, pkg) for name, pkg in sorted(folders.items())]


def verify(root):
    records = inventory(root)
    cargo, env = offline_cargo(root)
    with TemporaryDirectory(dir=root / ".tmp") as tmp:
        work = Path(tmp)
        for key in tuple(env):
            if key.startswith(("CARGO_", "RUSTC_", "RUSTFLAGS")):
                del env[key]
        env.update(CARGO_NET_OFFLINE="true")
        for step, command in (("build", release_build_command(cargo)),
                              ("test", [cargo, "test", "--workspace", "--locked", "--offline"])):
            home, target = work / f"{step}-home", work / f"{step}-target"
            home.mkdir()
            target.mkdir()
            env.update(CARGO_HOME=str(home), CARGO_TARGET_DIR=str(target))
            subprocess.run(command, cwd=root, env=env, check=True, stdout=sys.stderr)
            if step == "build" and not (target / "release/iuos_ring0.dll").is_file():
                raise ValueError("Release build did not produce the Windows Ring-0 DLL")
        version = subprocess.check_output([cargo, "-Vv"], cwd=root, env=env, text=True)
        target = "x86_64-pc-windows-gnu"
        if f"host: {target}" not in version.splitlines():
            raise ValueError(f"Expected Cargo host {target}")
        tree = subprocess.check_output([cargo, "tree", "--locked", "--offline", "-p", "iuos-ring0",
                                        "--edges", "normal", "--depth", "1", "--prefix", "none"],
                                       cwd=root, env=env, text=True)
        if "ed25519-dalek v2.2.0" not in tree.splitlines():
            raise ValueError("Missing active Ed25519 runtime dependency")

    return {"status": "OFFLINE_SUPPLY_VERIFIED", "cargo": version, "target": target, "packages": records,
            "lock_sha256": digest(root / "Cargo.lock"), "writes_authorized": False}


def main():
    try:
        result = verify(Path(__file__).resolve().parents[1])
    except (OSError, ValueError, KeyError, TypeError, StopIteration, subprocess.CalledProcessError) as exc:
        result = {"status": "CONDITION_NOT_MET", "reason": str(exc) or "Missing workspace package",
                  "writes_authorized": False}
    print(json.dumps(result, indent=2))
    return int(result["status"] != "OFFLINE_SUPPLY_VERIFIED")


if __name__ == "__main__":
    raise SystemExit(main())
