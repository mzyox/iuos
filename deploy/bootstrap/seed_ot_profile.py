"""Create credentials and configuration scoped to the local OT validation project."""

import json
import os
from pathlib import Path
from secrets import token_urlsafe
import sys

from iuos.adapters.http_client import AdapterError, HttpClient, UrllibHttpTransport

from .seed_config import load_seed_config

ROOT = Path(__file__).resolve().parents[2]
PROFILE_DIR = ROOT / ".tmp/native/automotive-check"
PROFILE = PROFILE_DIR / "ot.toml"
SCENARIO = json.loads((ROOT / "deploy/scenarios/discrete_ot.json").read_text(encoding="utf-8"))
PROJECT = "iuos-auto-validation"
FUXA = "http://127.0.0.1:38881"
PLC = "https://127.0.0.1:38443"


def devices(scenario=SCENARIO):
    return [row["resource_id"] for row in scenario["resources"]]


def _toml(sections):
    lines = []
    for name, values in sections.items():
        lines.append(f"[{name}]")
        for key, value in values.items():
            lines.append(f"{json.dumps(key)} = {json.dumps(value)}")
        lines.append("")
    return "\n".join(lines)


def _settings(source, config, scenario=SCENARIO):
    plant, ids = scenario["plant_namespace"], devices(scenario)
    settings = config["runtime"]
    runtime = {
        "plant_namespace": plant, "host": "127.0.0.1", "port": settings["port"],
        "state_dir": "../../state/discrete-ot", "connections_file": "ot-connections.json",
        "ring0_dll": os.path.relpath(source.parent / settings["ring0_dll"], PROFILE_DIR),
        "max_spindle_temp_c": settings["max_spindle_temp_c"], "timezone": "UTC", "shift_start": "00:00",
        "planning_model": "discrete_job_shop", "execution_source": "job_card", "compose_project": PROJECT,
    }
    cmd = [sys.executable, str(ROOT / "deploy/bootstrap/compile_openplc.py"), str(ROOT / ".tmp/native/strucpp")]
    plc = {"base_url": PLC, "modbus_host": "127.0.0.1", "modbus_port": 31502, "verify_tls": False,
           "username_env": "IUOS_AUTO_PLC_USER", "password_env": "IUOS_AUTO_PLC_PASSWORD",
           "resource_ids": [plant + ":" + name for name in ids], "compiler_command": cmd,
           "register_count": len(ids) * len(scenario["telemetry_tags"])}
    return dict(runtime=runtime, erpnext={**config["erpnext"], "timezone": "UTC"}, frepple=config["frepple"],
                fuxa={"base_url": FUXA, "poll_stale_seconds": 10.0}, openplc=plc, inventory=scenario["inventory"],
                resource_aliases={plant + ":" + name: name for name in ids})


def provision(source):
    config, credentials = load_seed_config(source)
    if (config["runtime"]["compose_project"] != PROJECT or
            credentials["erpnext"]["base_url"] != "http://127.0.0.1:38080" or
            credentials["frepple"]["base_url"] != "http://127.0.0.1:38085"):
        raise ValueError("Expected the dedicated local validation stack")
    file = PROFILE_DIR / "ot-connections.json"
    if file.exists():
        saved = json.loads(file.read_text(encoding="utf-8"))["openplc"]
        if saved["base_url"] != PLC:
            raise ValueError("Mismatched validation credentials")
    else:
        saved = dict(base_url=PLC, username="iuos-validation", password=token_urlsafe(32))
    settings = _settings(source, config)
    private = {key: credentials[key] for key in ("erpnext", "frepple")}
    private.update(openplc=saved, fuxa={"base_url": FUXA})
    file.write_text(json.dumps(private, indent=2), encoding="utf-8")
    client = HttpClient(PLC, transport=UrllibHttpTransport(False))
    account = {key: saved[key] for key in ("username", "password")}
    try:
        client.request("POST", "/api/login", body=account)
    except AdapterError as exc:
        if exc.status not in (401, 404):
            raise
        client.request("POST", "/api/create-user", body=account)
        client.request("POST", "/api/login", body=account)
    PROFILE.write_text(_toml(settings), encoding="utf-8")
