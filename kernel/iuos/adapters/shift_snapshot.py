"""Assemble the shift solver input from native ERPNext and frePPle records."""

from os import environ
from concurrent.futures import ThreadPoolExecutor

from iuos.domain import AdapterHealth
from iuos.domain.source_schema import COLUMNS

from .shift_erp import PROTOCOL, read_shift_erp
from .shift_frepple import read_shift_frepple


ERP_FIELDS = frozenset({"orders", COLUMNS["units"], "horizon_s", "transport_s", "buffers", COLUMNS["run_bounds"],
                        COLUMNS["caps"], COLUMNS["intake"], "date", "shift_start", "timezone"})
APS_FIELDS = frozenset({"lines", "setup"})
NATIVE_FIELDS = ERP_FIELDS | APS_FIELDS


def _connection(settings, credentials, fields):
    values = {"base_url": settings["base_url"]}
    for field in fields:
        if variable := settings.get(f"{field}_env"):
            values[field] = environ.get(variable) or credentials.get(variable, "")
    return values


def _erp_inputs(settings, connection, plant):
    data = read_shift_erp(settings, connection, {"plant_namespace": plant})
    if missing := ERP_FIELDS - data.keys():
        raise ValueError(f"ERPNext shift read-back is incomplete: {', '.join(sorted(missing))}")
    return data


def _aps_inputs(connection, plant, reader=None):
    opts = {"aps": reader} if reader is not None else {}
    data = read_shift_frepple(connection, {"plant_namespace": plant}, **opts)
    if missing := APS_FIELDS - data.keys():
        raise ValueError(f"frePPle shift read-back is incomplete: {', '.join(sorted(missing))}")
    stages = {line["stage"] for line in data["lines"].values()}
    if missing := set(PROTOCOL["required_stages"]) - stages:
        raise ValueError(f"Missing frePPle shift lines for {plant}: {', '.join(sorted(missing))}")
    if missing := stages - data["setup"].keys():
        raise ValueError(f"Missing frePPle shift setup matrices for {plant}: {', '.join(sorted(missing))}")
    return data


def read_shift_snapshot(config, credentials, plant, *, reader=None):
    """Read the configured plant's live solver input using environment credentials or saved fallbacks."""
    profile = {
        "erpnext": _connection(config["erpnext"], credentials, ("api_key", "api_secret")),
        "frepple": _connection(config["frepple"], credentials, ("username", "password")),
    }
    return read_shift_profile(config, profile, plant, reader=reader)


def read_shift_profile(config, profile, plant, *, reader=None):
    """Read the snapshot with service credentials already resolved by the bootstrap."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        aps_request = pool.submit(_aps_inputs, profile["frepple"], plant, reader)
        erp = _erp_inputs(config["erpnext"], profile["erpnext"], plant)
        aps = aps_request.result()
    return {"plant_namespace": plant, "planning_model": PROTOCOL["native_model"], **erp, **aps}


def _probe(product, read):
    try:
        read()
    except ValueError as exc:
        return AdapterHealth(False, str(exc))
    except Exception:
        return AdapterHealth(False, f"无法读取 {product} 的班次数据。")
    return AdapterHealth(True)


def shift_health(config, credentials, plant):
    def order():
        settings = config["erpnext"]
        return _erp_inputs(settings, _connection(settings, credentials, ("api_key", "api_secret")), plant)

    def schedule():
        return _aps_inputs(_connection(config["frepple"], credentials, ("username", "password")), plant)

    return {"order": _probe("ERPNext", order), "schedule": _probe("frePPle", schedule)}
