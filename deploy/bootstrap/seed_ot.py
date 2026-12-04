"""Seed and audit the discrete OT validation cell. Run from the repository root."""

import argparse
from copy import deepcopy
from datetime import timedelta
from io import BytesIO
import json
from pathlib import Path
from time import monotonic, sleep
from zipfile import ZipFile

from iuos.adapters import AdapterError, FreppleApsAdapter, FuxaScadaAdapter, OpenPlcAdapter

from . import seed_discrete as documents
from .compile_openplc import DEFAULT_MODBUS, MODBUS_CONFIG
from .seed_config import load_seed_config
from .seed_discrete_frepple import reset_schedule, seed_schedule
from .seed_ot_profile import FUXA, PLC, PROFILE, PROJECT, ROOT, SCENARIO, devices, provision
from .seed_stack import IDLE_PROGRAM, erp_ensure, seed_fuxa

PLANT = SCENARIO["plant_namespace"]


def seed_plant(erp, aps, project, anchor):
    if project != PROJECT or erp.base_url != "http://127.0.0.1:38080" or aps["base_url"] != "http://127.0.0.1:38085":
        raise ValueError("OT transactions require the dedicated validation project")
    reset_schedule(aps, PLANT)
    data = documents.seed(erp, anchor)
    stations = {row["resource_id"]: row["role"] for row in SCENARIO["resources"]}
    for name, role in stations.items():
        row = erp_ensure(erp, "Workstation", {"workstation_name": name}, workstation_type=role, production_capacity=1)
        if row["name"] != name or row["workstation_type"] != role or row["production_capacity"] != 1:
            raise ValueError(f"ERPNext workstation mismatch for {name}")
    routing = dict(zip(documents.STEPS, zip(documents.ROLES, (75, 90), strict=True), strict=True))
    seed_schedule(aps, project, PLANT, stations, routing, dict.fromkeys(data["orders"], 1),
                  anchor + timedelta(hours=8))
    port = FreppleApsAdapter(aps["base_url"], aps["username"], aps["password"])
    prefix = PLANT + ":"
    actual = {r["name"][len(prefix):]: r["category"] for r in port.rows("resource", {"location": PLANT})
              if r["name"].startswith(prefix)}
    if actual != stations:
        raise ValueError(f"frePPLe resource scope mismatch: {actual}")
    return {**data, "resources": list(stations)}


def reset_plant(erp, credentials):
    """Restore the legacy two-station routing after clearing the shared transactions."""
    if erp.base_url != "http://127.0.0.1:38080" or credentials["base_url"] != "http://127.0.0.1:38085":
        raise ValueError("Expected dedicated validation ERPNext and frePPLe endpoints")
    documents.reset_plant(erp, credentials)
    aps = FreppleApsAdapter(credentials["base_url"], credentials["username"], credentials["password"])
    added = {PLANT + ":" + name for name in set(devices()).difference(documents.STATIONS)}
    operations = {f"{PLANT}:op:{name}" for name in documents.STEPS}

    def links():
        return [row for row in aps.rows("operationresource", {"source": PLANT})
                if row["source"] == PLANT and row["resource"] in added and row["operation"] in operations]

    for row in links():
        aps.request("DELETE", f"/api/input/operationresource/{int(row['id'])}/")
    if links():
        raise ValueError("frePPLe still has the validation alternate resource load")


def _ports(profile=PROFILE):
    cfg, credentials = load_seed_config(profile)
    plc, user = cfg["openplc"], credentials["openplc"]
    aliases = cfg["resource_aliases"]
    if ((plc["base_url"], plc["modbus_host"], plc["modbus_port"]) != (PLC, "127.0.0.1", 31502)
            or cfg["fuxa"]["base_url"] != FUXA or cfg["runtime"]["compose_project"] != PROJECT):
        raise ValueError("Expected local validation OT profile")
    control = OpenPlcAdapter(PLC, "127.0.0.1", 31502, username=user["username"], password=user["password"],
                             verify_tls=False, resource_ids=[aliases[n] for n in plc["resource_ids"]],
                             register_count=plc["register_count"], compiler=plc["compiler_command"])
    return FuxaScadaAdapter(FUXA, resource_aliases=aliases), control


def _baseline(control, scenario=SCENARIO):
    config = deepcopy(DEFAULT_MODBUS)
    count = len(devices(scenario)) * len(scenario["telemetry_tags"])
    config["buffer_mapping"]["holding_registers"].update(qw_count=0, mw_count=count)
    prior = BytesIO()
    with ZipFile(prior, "w") as archive:
        archive.writestr(MODBUS_CONFIG, json.dumps(config))
    return IDLE_PROGRAM, control._program.compile(IDLE_PROGRAM, prior.getvalue())


def restore_project(control, scenario=SCENARIO):
    program = control._program
    headers = program.authenticate()
    baseline = _baseline(control, scenario)
    status = program.status(headers)
    if status == "EMPTY" or program.snapshot(headers) != baseline:
        program.upload(headers, *baseline, True)
    elif status != "RUNNING":
        program._resume(headers)
    if program.status(headers) != "RUNNING" or program.snapshot(headers) != baseline:
        raise ValueError("OpenPLC safe baseline failed read-back")


def _device(resource, scenario=SCENARIO):
    if resource not in devices(scenario):
        raise ValueError("Unexpected validation workstation")
    return f"iuos-{scenario['plant_namespace']}:{resource}"


def _wait(observe, accept, detail, timeout=18):
    end = monotonic() + timeout
    while monotonic() < end:
        sample = observe()
        if accept(sample):
            return sample
        sleep(.3)
    raise TimeoutError(f"Timed out waiting for {detail}: {sample}")


def set_health(telemetry, resource, *, state=None, spindle_temp_c=None, alarm_code=None, power_kw=None,
               scenario=SCENARIO):
    if telemetry.base_url != FUXA:
        raise ValueError("Health inputs may only be seeded on the validation SCADA")
    readings = dict(state=state, spindle_temp_c=spindle_temp_c, alarm_code=alarm_code, power_kw=power_kw)
    tags = [{"id": f"{_device(resource, scenario)}-{key}", "value": value} for key, value in readings.items()
            if value is not None]
    # FUXA temporarily returns 400 while rebuilding its Modbus client after a PLC reload.
    # Replaying absolute lab input values is idempotent. Retain the error if the link stays down.
    end = monotonic() + 20
    while True:
        try:
            telemetry.request("POST", "/api/setTagValue", body={"tags": tags})
            break
        except AdapterError as exc:
            if exc.status != 400 or monotonic() >= end:
                exc.add_note(f"FUXA rejected the validation input values for {resource}: {readings}")
                raise
            sleep(.5)
    logical_states = {0: "idle", 1: "running", 2: "stopped"}

    def accept(samples):
        if len(samples) != 1 or samples[0].measurements.get("stale"):
            return False
        row = samples[0]
        return ((state is None or row.state.value == logical_states[state])
                and all(row.measurements.get(k) == v for k, v in readings.items() if v is not None and k != "state"))

    return _wait(lambda: telemetry.read_telemetry([resource]), accept, f"FUXA {resource} health")[0]


def set_polling(telemetry, resource, *, enabled):
    if telemetry.base_url != FUXA:
        raise ValueError("Expected the validation SCADA")
    project = telemetry.request("GET", "/api/project")
    device = project["devices"][_device(resource)]
    if device["enabled"] != enabled:
        device["enabled"] = enabled
        telemetry.request("POST", "/api/project", body=project)
    def settled(samples):
        if {sample.resource_id for sample in samples} != set(devices()):
            return False
        return all(bool(sample.measurements.get("stale")) == (sample.resource_id == resource and not enabled)
                   for sample in samples)

    _wait(telemetry.read_telemetry, settled, f"FUXA {resource} polling={enabled}")


def seed_points(*, profile=PROFILE, scenario=SCENARIO):
    telemetry, control = _ports(profile)
    restore_project(control, scenario)
    resources = devices(scenario)
    qualified = [{"resource_id": f"{scenario['plant_namespace']}:{r}"} for r in resources]
    seed_fuxa({"base_url": FUXA}, {**scenario, "resources": qualified})
    # A previously sampled frame can still be within stale_seconds while the socket reconnects.
    first = {r.resource_id: r.observed_at for r in telemetry.read_telemetry()}
    rows = _wait(telemetry.read_telemetry, lambda samples: {r.resource_id for r in samples} == set(resources) and all(
        not r.measurements.get("stale") and r.observed_at > first.get(r.resource_id, "") for r in samples),
        "a new Modbus poll after project initialization", timeout=30)
    for row in rows:
        if row.state.value != "idle" or any(row.measurements.values()):
            set_health(telemetry, row.resource_id, state=0, spindle_temp_c=0, alarm_code=0, power_kw=0,
                       scenario=scenario)
    return check_points(telemetry, control, scenario=scenario)


def _check_scada(telemetry, managed, restoring):
    idle = dict(spindle_temp_c=0, alarm_code=0, power_kw=0)

    def ready(rows):
        if len(rows) != len(managed) or {row.resource_id for row in rows} != managed:
            raise ValueError("SCADA and OpenPLC resource lists differ")
        fresh = True
        for row in rows:
            if row.state.value == "idle" and row.measurements == idle:
                continue
            # FUXA reports missing tags as STOPPED until the first poll after a PLC reload.
            empty = (row.state.value == "stopped" and not row.observed_at and row.measurements == {"stale": True})
            expired = row.state.value == "idle" and row.measurements == dict(idle, stale=True)
            if not restoring or not (empty or expired):
                raise ValueError(f"Unexpected SCADA readings: {row}")
            fresh = False
        return fresh

    if restoring:
        _wait(telemetry.read_telemetry, ready, "fresh FUXA readings after PLC restoration")
    else:
        ready(telemetry.read_telemetry())


def check_points(telemetry=None, control=None, *, scenario=SCENARIO, restoring=False):
    if telemetry is None:
        telemetry, control = _ports()
    managed = set(devices(scenario))
    project = telemetry.request("GET", "/api/project")
    fields = scenario["telemetry_tags"]
    for index, resource in enumerate(devices(scenario)):
        device = project["devices"][_device(resource, scenario)]
        expected = {field: str(index * len(fields) + i) for i, field in enumerate(fields, 1)}
        actual = {t["name"]: t["address"] for t in device["tags"].values()}
        if actual != expected or not device["enabled"] or device["property"]["address"] != scenario["control"]["fuxa_endpoint"]:
            raise ValueError(f"FUXA point layout mismatch for {resource}")
    plc = control.read_control()
    if managed != {r.resource_id for r in plc}:
        raise ValueError("SCADA and OpenPLC resource lists differ")
    for row in plc:
        if (set(row.project_resources) != managed or len(row.registers) != len(managed) * len(fields)
                or any(row.registers.values())):
            raise ValueError(f"OpenPLC register image mismatch for {row.resource_id}")
    program = control._program
    headers = program.authenticate()
    if program.status(headers) != "RUNNING" or program.snapshot(headers) != _baseline(control, scenario):
        raise ValueError("OpenPLC baseline program or runtime mismatch")
    _check_scada(telemetry, managed, restoring)
    return plc[0].program_version


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "reset", "check"))
    parser.add_argument("--config", default=ROOT / "iuos.toml", type=Path)
    options = parser.parse_args()
    if options.action == "prepare":
        provision(options.config.resolve())
    version = check_points() if options.action == "check" else seed_points()
    print(f"{PROFILE}: {len(devices())} workstations, all points idle, OpenPLC RUNNING {version}")


if __name__ == "__main__":
    main()
