"""Build the Windows Ring-0 DLL with the offline Cargo cache."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


TARGET_DIR = Path(".tmp/rust-target")
DLL_PATH = TARGET_DIR / "release/iuos_ring0.dll"


def offline_cargo(root):
    env = os.environ.copy()
    runtime = root / ".tmp"
    runtime.mkdir(exist_ok=True)
    env["TEMP"] = env["TMP"] = str(runtime)
    env["CARGO_TARGET_DIR"] = str(root / TARGET_DIR)

    if "IUOS_RUST_CACHE" in env:
        cache = Path(env["IUOS_RUST_CACHE"])
        cargo = cache / "cargo/bin/cargo.exe"
        rustup = cache / "rustup"
        if not cache.is_absolute() or not cargo.is_file() or not rustup.is_dir():
            raise SystemExit("IUOS_RUST_CACHE requires an absolute root with cargo/bin/cargo.exe and rustup/.")
        env["CARGO_HOME"] = str(cache / "cargo")
        env["RUSTUP_HOME"] = str(rustup)
        env["PATH"] = os.pathsep.join(filter(None, (str(cargo.parent), env.get("PATH"))))
        return str(cargo), env

    cargo = shutil.which("cargo", path=env.get("PATH"))
    if cargo is None:
        raise SystemExit("Offline Rust build requires Cargo.")
    return cargo, env


def release_build_command(cargo):
    return [cargo, "build", "--workspace", "--release", "--locked", "--offline"]


def publish(root, artifact):
    """Validate a private copy, then switch the runtime file in one filesystem operation."""
    destination = root / DLL_PATH
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as folder:
        staged = Path(folder) / destination.name
        shutil.copyfile(artifact, staged)
        probe = ("import sys; sys.path.insert(0, sys.argv[1]); "
                 "from iuos.ring0 import RustRing0Bridge; RustRing0Bridge(sys.argv[2]).close()")
        subprocess.run([sys.executable, "-I", "-B", "-c", probe, str(root / "kernel"), str(staged)], check=True)
        try:
            staged.replace(destination)
        except PermissionError as exc:
            raise SystemExit(f"Cannot replace {destination}. Close the owning workstation and retry.") from exc
    return destination


def main():
    root = Path(__file__).resolve().parents[1]
    cargo, env = offline_cargo(root)
    target = root / ".tmp/build-rust-target"
    env["CARGO_TARGET_DIR"] = str(target)
    subprocess.run(release_build_command(cargo), cwd=root, env=env, check=True)
    print(publish(root, target / "release" / DLL_PATH.name))


if __name__ == "__main__":
    main()
