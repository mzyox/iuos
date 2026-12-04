"""Load application settings from the local TOML configuration."""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import tomllib
from types import MappingProxyType
from typing import Mapping

from iuos.adapters.planning import planning_model
from iuos.domain.plant_time import plant_zone


_ROOT = Path(__file__).resolve().parents[3]
_RELEASE_DLL = Path("crates/iuos-ring0/target/release/iuos_ring0.dll")
_BUILT_DLL = Path(".tmp/rust-target/release/iuos_ring0.dll")
_CONNECTION_FIELDS = {
    "erpnext": ("api_key", "api_secret"),
    "frepple": ("username", "password"),
    "fuxa": ("api_key", "username", "password"),
    "openplc": ("username", "password"),
}


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    plant_namespace: str
    host: str
    port: int
    state_dir: Path
    ring0_dll: Path
    max_spindle_temp_c: float
    shift_start: str
    raw_config: Mapping = field(repr=False)
    timezone: str = "UTC"
    connections_file: Path | None = None
    planning_model: str = "discrete_job_shop"
    agent_config_file: Path | None = None
    connections_explicit: bool = False


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def connection_source(source: Path, settings: Mapping) -> tuple[Path, bool]:
    explicit = "connections_file" in settings or "IUOS_CONNECTIONS_FILE" in os.environ
    value = settings.get("connections_file", os.environ.get("IUOS_CONNECTIONS_FILE", ".tmp/native/connections.json"))
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Invalid connections file setting")
    try:
        return (source.parent / value).resolve(), explicit
    except (OSError, ValueError, RuntimeError):
        raise ValueError("Invalid connections file path") from None


def read_adapter_credentials(config: RuntimeConfig) -> dict[str, str]:
    return read_connection_credentials(config.raw_config, config.connections_file, required=config.connections_explicit)


def read_connection_credentials(config: Mapping, connections_file: Path | None, *, required=False) -> dict[str, str]:
    if connections_file is None:
        return {}
    try:
        profile = json.loads(connections_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        if required:
            raise ValueError("Cannot read selected connections file as JSON") from None
        return {}
    if not isinstance(profile, dict) or not profile.keys() & _CONNECTION_FIELDS.keys():
        if required:
            raise ValueError("Expected service sections in selected connections file")
        return {}
    result, variables = {}, set()
    matched = False
    for service, fields in _CONNECTION_FIELDS.items():
        settings = config.get(service, {})
        for key in fields:
            variable = settings.get(f"{key}_env")
            if variable:
                if variable in variables:
                    raise ValueError("Use distinct credential variables for connections")
                variables.add(variable)
        if service not in profile or service not in config:
            continue
        saved, base_url = profile[service], settings.get("base_url")
        if not isinstance(saved, dict) or not isinstance(base_url, str) or not base_url or saved.get("base_url") != base_url:
            if required:
                raise ValueError(f"Check {service} base_url in selected connections file")
            continue
        matched = True
        for key in fields:
            variable, value = settings.get(f"{key}_env"), saved.get(key)
            if required and key in saved and not isinstance(value, str):
                raise ValueError(f"Invalid {service} credential in selected connections file")
            if isinstance(variable, str) and variable and isinstance(value, str) and value:
                result[variable] = value
    if required and not matched:
        raise ValueError("No configured services in selected connections file")
    return result


def check_approval_policy(settings: Mapping) -> None:
    if settings.get("approval_policy", "hmac") != "hmac" or settings.get("require_ed25519", False) is not False:
        raise ValueError("Unsupported approval policy. Personnel signature verification is unavailable")


def load_config(path: str | Path | None = None) -> RuntimeConfig:
    if path is None:
        options = (Path("iuos.toml"), Path("iuos.toml.example"), _ROOT / "iuos.toml.example")
        path = next((candidate for candidate in options if candidate.is_file()), options[-1])
    source = Path(path).resolve()
    with source.open("rb") as stream:
        raw = tomllib.load(stream)
    settings = raw["runtime"]
    check_approval_policy(settings)
    timezone, shift_start = settings.get("timezone", "UTC"), settings.get("shift_start", "08:00")
    plant_zone(timezone)
    dll = _runtime_library(source.parent / settings["ring0_dll"])
    connections, explicit = connection_source(source, settings)
    return RuntimeConfig(
        plant_namespace=settings["plant_namespace"], host=settings["host"], port=settings["port"],
        state_dir=(source.parent / settings["state_dir"]).resolve(), ring0_dll=dll,
        max_spindle_temp_c=float(settings["max_spindle_temp_c"]), shift_start=shift_start,
        raw_config=_freeze(raw), timezone=timezone,
        connections_file=connections, connections_explicit=explicit,
        planning_model=planning_model(settings, raw),
        agent_config_file=_relative_path(source, settings.get("agent_config_file")),
    )


def _relative_path(source, setting):
    return (source.parent / setting).resolve() if setting else None


def _runtime_library(configured):
    path = configured.resolve()
    release, built = _ROOT / _RELEASE_DLL, _ROOT / _BUILT_DLL
    if path != built and (path != release or release.is_file()):
        return path
    # The verification runner may use a drive junction or a different path spelling.
    # Only its own build may override the default, never a site-specific library.
    override = os.environ.get("IUOS_RING0_DLL")
    gate = _ROOT / ".tmp/verify-rust-target/release/iuos_ring0.dll"
    if override and Path(override).resolve() == gate.resolve():
        return gate
    return built if built.is_file() else path
