"""Package the standalone v1 and v1.1 kits in deterministic order, without repository paths or caches."""

from os import replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "southbound_kit"
DIST = ROOT / ".tmp/dist/iuos-southbound-kit-v1.zip"
DIST_V1_1 = DIST.with_name("iuos-southbound-kit-v1.1.zip")


def distribution_files(version="1.0"):
    if version not in ("1.0", "1.1"):
        raise ValueError("Unsupported kit version")
    if version == "1.1":
        yield from ("PROTOCOL_V1_1.md", "schemas/protocol_v1_1.json")
    yield from ("PROTOCOL_V1.md", "README.md", "schemas/protocol_v1.json")
    for folder, extensions in (("examples", {".json"}), ("mock_receiver", {".py", ".html", ".js", ".css"})):
        files = sorted(p for p in (KIT / folder).rglob("*") if p.suffix in extensions)
        if not files:
            raise FileNotFoundError(folder)
        for path in files:
            name = path.relative_to(KIT).as_posix()
            extensions_only = {"mock_receiver/contract_v1_1.py", "mock_receiver/batch_contract.py"}
            if version == "1.0" and (name.startswith("examples/v1_1/") or name in extensions_only):
                continue
            yield name


def export(version="1.0"):
    destination = {"1.0": DIST, "1.1": DIST_V1_1}[version]
    DIST.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=DIST.parent, delete=False) as scratch:
        temp = Path(scratch.name)
    try:
        with ZipFile(temp, "w") as bundle:
            for name in distribution_files(version):
                info = ZipInfo(name)
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                bundle.writestr(info, (KIT / name).read_bytes(), compress_type=ZIP_DEFLATED)
        replace(temp, destination)
    finally:
        temp.unlink(missing_ok=True)
    return destination


if __name__ == "__main__":
    for version in ("1.0", "1.1"):
        print(export(version))
