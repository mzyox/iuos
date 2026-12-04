"""Resolve native device identifiers and optional OT connection settings."""

from os import environ
from typing import Mapping

from .fuxa_scada import FuxaScadaAdapter
from .http_client import AdapterError
from .openplc import OpenPlcAdapter


def credential(fallback, section, key):
    variable = section.get(f"{key}_env")
    return (environ.get(variable) or fallback.get(variable, "")) if variable else ""


def resource_aliases(config):
    aliases = config.get("resource_aliases", {})
    if (not isinstance(aliases, Mapping) or any(not isinstance(name, str) or not name.strip()
            for pair in aliases.items() for name in pair) or aliases.keys() & set(aliases.values())
            or len(set(aliases.values())) != len(aliases)):
        raise AdapterError("resource_aliases must map distinct native IDs directly to unique canonical IDs")
    return aliases


def build_telemetry(config, secret, aliases, transport=None):
    if "fuxa" not in config:
        return None
    fuxa = config["fuxa"]
    return FuxaScadaAdapter(fuxa["base_url"], float(fuxa.get("poll_stale_seconds", 10.0)),
                            api_key=secret(fuxa, "api_key"), username=secret(fuxa, "username"),
                            password=secret(fuxa, "password"), transport=transport, resource_aliases=aliases)


def build_control(config, secret, aliases, transport, modbus):
    if "openplc" not in config:
        return None
    plc = config["openplc"]
    primary = plc.get("resource_id", "plc")
    managed = plc.get("resource_ids")
    if isinstance(managed, (tuple, list)):
        managed = [aliases.get(name, name) for name in managed]
    return OpenPlcAdapter(plc["base_url"], plc["modbus_host"], int(plc.get("modbus_port", 1502)),
                          username=secret(plc, "username"), password=secret(plc, "password"),
                          verify_tls=plc.get("verify_tls", True), transport=transport, modbus=modbus,
                          resource_id=aliases.get(primary, primary), resource_ids=managed,
                          unit_id=int(plc.get("unit_id", 1)), start_addr=int(plc.get("start_addr", 0)),
                          register_count=int(plc.get("register_count", 8)), compiler=plc.get("compiler_command"))
