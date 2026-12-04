"""Assemble the battery validation ports from the dedicated stack's credentials."""

from datetime import UTC, datetime
import json

from . import seed_ot_profile as discrete
from .seed_config import load_seed_config

PROFILE = discrete.PROFILE.with_name("battery-ot.toml")
SCENARIO = json.loads((discrete.ROOT / "deploy/scenarios/battery_module_ot.json").read_text(encoding="utf-8"))
PLANT = SCENARIO["plant_namespace"]


def settings(source, config, anchor):
    if (config["runtime"].get("compose_project"), config["erpnext"]["base_url"], config["frepple"]["base_url"]) != (
            discrete.PROJECT, "http://127.0.0.1:38080", "http://127.0.0.1:38085"):
        raise ValueError("Battery transactions require the dedicated validation project")
    if anchor.utcoffset() is None or anchor.microsecond:
        raise ValueError("The battery shift must begin on a timezone-aware whole second")
    raw = discrete._settings(source, config, SCENARIO)
    raw["runtime"].update(state_dir="../../state/battery-ot", shift_started_at=anchor.astimezone(UTC).isoformat())
    return raw


def provision(anchor=None):
    if anchor is None:
        anchor = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    if not discrete.PROFILE.is_file():
        discrete.provision(discrete.ROOT / "iuos.toml")
    config, _ = load_seed_config(discrete.PROFILE)
    raw = settings(discrete.PROFILE, config, anchor)
    PROFILE.write_text(discrete._toml(raw), encoding="utf-8")
    return PROFILE
