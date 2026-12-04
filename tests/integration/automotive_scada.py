"""Temporary automotive tags in the native FUXA validation server. No PLC connection."""

from contextlib import ExitStack, contextmanager
from dataclasses import replace
from time import monotonic, sleep
from types import MappingProxyType
from uuid import uuid4

from iuos.adapters.fuxa_scada import FuxaScadaAdapter
from iuos.adapters.shift_frepple import read_shift_frepple


FUXA = "http://127.0.0.1:38881"


def device_config(plant, resource, run):
    uid = f"iuos-southbound-{run}-{resource}"
    values = dict(state="0", spindle_temp_c="24", alarm_code="0", power_kw="2.5")
    tags = {f"{uid}-{key}": dict(id=f"{uid}-{key}", name=key, type="number", init=initial)
            for key, initial in values.items()}
    return dict(id=uid, name=f"{plant}:{resource}", type="FuxaServer", enabled=True,
                polling=500, property={}, tags=tags)


def validate_unused(existing, candidate):
    if any(row["id"] == candidate["id"] or row["name"] == candidate["name"] or
           set(row.get("tags", {})).intersection(candidate["tags"]) for row in existing.values()):
        raise ValueError("FUXA device name, identifier or tag already exists")


def remove_owned(port, device):
    current = port.request("GET", "/api/project")["devices"].get(device["id"])
    if current is None:
        return
    if current != device:
        raise RuntimeError("FUXA validation device changed externally, review before removal")
    port.request("POST", "/api/projectData", body={"cmd":"del-device", "data":device})
    if device["id"] in port.request("GET", "/api/project")["devices"]:
        raise RuntimeError("FUXA retained validation device " + device["id"])


def wait_samples(port, resources):
    deadline = monotonic() + 20
    first = {}
    while monotonic() < deadline:
        samples = {s.resource_id: s for s in port.read_telemetry(resources)}
        if samples.keys() == set(resources) and all(s.observed_at and s.state.value == "idle"
                and not s.measurements.get("stale") and s.measurements.get("spindle_temp_c") == 24
                and s.measurements.get("power_kw") == 2.5 and s.measurements.get("alarm_code") == 0
                for s in samples.values()):
            ticks = {k:s.observed_at for k,s in samples.items()}
            if first and all(ticks[k] > first[k] for k in ticks):
                return {"first_observed_at":first,"next_observed_at":ticks}
            if not first:
                first = ticks
        sleep(.25)
    raise AssertionError("FUXA did not independently poll all dedicated automotive validation tags twice")


@contextmanager
def automotive_scada(testcase, runtime_config):
    raw = runtime_config.raw_config
    plant = runtime_config.plant_namespace
    if (plant != "plant.default.automotive" or testcase.plant != plant
            or raw["runtime"].get("compose_project") != "iuos-auto-validation"
            or raw["erpnext"]["base_url"] != "http://127.0.0.1:38080"
            or raw["frepple"]["base_url"] != "http://127.0.0.1:38085" or "openplc" in raw):
        raise ValueError("Expected the isolated local automotive shift profile without a PLC port")
    lines = read_shift_frepple(testcase.credentials["frepple"], {"plant_namespace":plant})["lines"]
    if not lines:
        raise ValueError("No automotive workstations in the native frePPLe data")
    run = uuid4().hex
    devices = [device_config(plant, key, run) for key in sorted(lines)]
    aliases = {row["name"]: key for row,key in zip(devices,sorted(lines))}
    port = FuxaScadaAdapter(FUXA, resource_aliases=aliases)
    with ExitStack() as owned:
        for device in devices:
            validate_unused(port.request("GET", "/api/project")["devices"], device)
            owned.callback(remove_owned, port, device)
            port.request("POST", "/api/projectData", body={"cmd":"set-device", "data":device})
        evidence = wait_samples(port, tuple(sorted(lines)))
        testcase.automotive_scada_evidence = {"source":"FUXA native validation tags", "device_type":"FuxaServer",
            "input_kind":"isolated_virtual_sensor", "devices":[d["id"] for d in devices], **evidence}
        yield replace(runtime_config, raw_config=MappingProxyType({**raw, "fuxa":{"base_url":FUXA},
                                                                   "resource_aliases":aliases}))
