"""Combine measurements made by the scale benchmark and the two native validation plants."""

from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
from tempfile import NamedTemporaryFile


PLANTS = ("plant.default.automotive", "plant.default.discrete")


def _run_scale(root, verification_id):
    key = sha256(verification_id.encode()).hexdigest()
    return root / ".tmp/t2/runs" / (key + ".json")


def record_scale(root, data):
    # A concurrent plain gate may refresh scale.json while a native run is still collecting evidence.
    paths = [root / ".tmp/t2/scale.json"]
    if data.get("verification_id"):
        paths.insert(0, _run_scale(root, data["verification_id"]))
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as scratch:
            json.dump(data, scratch, allow_nan=False, indent=2)
        Path(scratch.name).replace(path)


def _measurement(path, verification_id):
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if data.get("verification_id") == verification_id else {}


def _native_checks(data):
    baseline = data["before_native_sha256"]
    return {
        "uncached_state_under_2s": 0 <= data["uncached_state_s"] < 2,
        "live_p95_under_20ms": data["live"]["samples"] > 0 and 0 <= data["live"]["p95_ms"] < 20,
        "replay_p95_under_500ms": data["replay"]["samples"] > 0 and 0 <= data["replay"]["p95_ms"] < 500,
        "what_if_under_5s": 0 <= data["what_if_s"] < 5,
        "what_if_zero_commits": data["what_if_commits"] == 0,
        "zero_duplicate_postings": data["duplicate_postings"] == 0,
        "zero_unauthorized_production_writes": data["unauthorized_production_writes"] == 0,
        "zero_residual_business_records": data["residual_business_records"] == 0,
        "baseline_restored": bool(baseline) and baseline == data["restored_native_sha256"],
        "audit_chain_valid": data["audit_chain_valid"] is True,
    }


def _scale_checks(data):
    return {
        "primary_units_1000": data["primary_units"] == 1000,
        "resource_nodes_200": data["resources"] == 200,
        "throughput_at_least_100_eps": data["events_per_second"] >= 100,
        "live_p95_under_20ms": data["live_samples"] > 0 and 0 <= data["live"]["p95_ms"] < 20,
        "replay_p95_under_500ms": data["replay_samples"] > 0 and 0 <= data["replay"]["p95_ms"] < 500,
        "sse_p95_under_500ms": data["sse_samples"] > 0 and 0 <= data["sse"]["p95_ms"] < 500,
        "zero_duplicate_postings": data["duplicate_postings"] == 0,
    }


def write_report(root: Path, verification_id: str, failure=""):
    folder = root / ".tmp/t4"
    folder.mkdir(parents=True, exist_ok=True)
    path = _run_scale(root, verification_id)
    scale = _measurement(path if path.exists() else root / ".tmp/t2/scale.json", verification_id)
    plants = {name: _measurement(folder / f"{name}.json", verification_id) for name in PLANTS}
    checks = {"scale": _scale_checks(scale) if scale else {"measurements_available": False}}
    for name, data in plants.items():
        checks[name] = (_native_checks(data) if data.get("plant_namespace") == name
                        else {"measurements_available": False})
    passed = not failure and all(all(group.values()) for group in checks.values())
    report = dict(verification_id=verification_id, generated_at=datetime.now(UTC).isoformat(),
                  all_slas_passed=passed, checks=checks, scale=scale, plants=plants)
    if failure:
        report["verification_error"] = failure
    with NamedTemporaryFile("w", encoding="utf-8", dir=folder, delete=False) as scratch:
        json.dump(report, scratch, ensure_ascii=False, allow_nan=False, indent=2)
        scratch.write("\n")
    Path(scratch.name).replace(folder / "sla_report.json")
    return report
