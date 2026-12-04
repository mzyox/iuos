"""Return a configured shift to its opening material and dispatch state."""

from urllib.parse import quote

from iuos.adapters.shift_erp import erp_client
from iuos.adapters.shift_frepple import frepple_client
from iuos.adapters.erpnext_dispatch import DOCTYPE
from iuos.domain import sha256_hex

if __package__:
    from .reset_automotive_materials import reset_configured_arrivals
else:
    from reset_automotive_materials import reset_configured_arrivals


def _dispatch_keys(erp, aps, plant):
    fields = ("name", "dispatch_key", "execution_id", "plant_namespace")
    executions = []
    for row in erp.list(DOCTYPE, fields, (("plant_namespace", "=", plant),)):
        if row["plant_namespace"] == plant:
            expected = sha256_hex((plant, row["execution_id"]))
            if row["dispatch_key"] != expected or row["name"] != expected:
                raise ValueError("MES 派工标识与厂区不匹配。")
            executions.append(expected)
    allocations = []
    prefix = plant + ":"
    op_prefix = prefix + "op:"
    for row in aps.rows("manufacturingorder", {"source__startswith": prefix}):
        source, operation = row.get("source") or "", row.get("operation") or ""
        if source.startswith(prefix) and operation.startswith(op_prefix) and row.get("demand") == source:
            key = "allocation-" + sha256_hex((source[len(prefix):], operation[len(op_prefix):]))
            if row["reference"] in (key, prefix + key):
                allocations.append(row["reference"])
    return executions, allocations


def reset_dispatches(erp, aps, plant):
    if not plant or not plant.strip():
        raise ValueError("必须指定待复位厂区。")
    executions, allocations = _dispatch_keys(erp, aps, plant)
    if executions:
        erp.request("POST", "/api/method/iuos_mes.api.reset_validation_dispatch", body={"plant_namespace": plant})
    for key in allocations:
        aps.request("DELETE", f"/api/input/manufacturingorder/{quote(key, safe='')}/")
    if any(_dispatch_keys(erp, aps, plant)):
        raise ValueError("仍有厂区派工记录，请检查外部变更后重新复位。")
    return len(executions), len(allocations)


def reset_configured_shift(config, profile, scenario):
    arrivals = reset_configured_arrivals(config, profile, scenario)
    erp = erp_client(config["erpnext"], profile["erpnext"])
    executions, allocations = reset_dispatches(erp, frepple_client(profile["frepple"]), scenario["plant_namespace"])
    print(f"Restored {len(arrivals)} arrivals; removed {allocations} APS and {executions} MES dispatch records.")
