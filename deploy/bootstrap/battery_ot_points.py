"""Switch point maps on the dedicated validation PLC and restore the discrete cell."""

from . import seed_ot
from .battery_ot_profile import PROFILE, SCENARIO
from .seed_ot_profile import FUXA, devices


def _remove_points(telemetry, scenario):
    if telemetry.base_url != FUXA:
        raise ValueError("Expected dedicated validation SCADA")
    project = telemetry.request("GET", "/api/project")
    keys = {seed_ot._device(resource, scenario) for resource in devices(scenario)}
    remaining = {k: v for k, v in project["devices"].items() if k not in keys}
    if len(remaining) != len(project["devices"]):
        telemetry.request("POST", "/api/project", body={**project, "devices": remaining})
        if keys.intersection(telemetry.request("GET", "/api/project")["devices"]):
            raise RuntimeError("FUXA retained points from the previous validation cell")


def seed_points():
    telemetry, _ = seed_ot._ports(PROFILE)
    try:
        _remove_points(telemetry, seed_ot.SCENARIO)
        return seed_ot.seed_points(profile=PROFILE, scenario=SCENARIO)
    except Exception:
        restore_points()
        raise


def check_points():
    return seed_ot.check_points(*seed_ot._ports(PROFILE), scenario=SCENARIO)


def restore_points():
    telemetry, _ = seed_ot._ports()
    _remove_points(telemetry, SCENARIO)
    return seed_ot.seed_points()


def set_hot(resource="B5-POT1", temperature=110):
    telemetry, control = seed_ot._ports(PROFILE)
    sample = seed_ot.set_health(telemetry, resource, spindle_temp_c=temperature, scenario=SCENARIO)
    fields = SCENARIO["telemetry_tags"]
    register = devices(SCENARIO).index(resource) * len(fields) + fields.index("spindle_temp_c")
    if control.read_control()[0].registers[str(register)] != temperature:
        raise RuntimeError("FUXA and the independent Modbus temperature read disagree")
    return sample
