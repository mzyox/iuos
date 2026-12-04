"""Restore the configured arrival clocks without reseeding the plant."""

from iuos.adapters.shift_erp import MATERIAL_SUPPLY, PROTOCOL, erp_client
from iuos.domain.shift_time import material_availability


def _current_clock(row, calendar):
    try:
        return material_availability(row.get("available_time"), calendar)[0]
    except ValueError:
        return None


def _arrival_updates(http, scenario):
    plant = scenario["plant_namespace"]
    supplies = scenario.get("materials", {}).get("supplies", ())
    if not supplies:
        raise ValueError("The automotive scenario has no material arrivals to reset")
    expected = {row["id"]: row for row in supplies}
    if len(expected) != len(supplies):
        raise ValueError("Duplicate material supply ID in the automotive scenario")
    native = {}
    for row in http.list(MATERIAL_SUPPLY, ["name"], [("plant_namespace", "=", plant)]):
        supply = http.document("GET", MATERIAL_SUPPLY, row["name"])
        supply_id = str(supply.get("supply_id") or "").strip()
        if supply.get("plant_namespace") != plant or supply_id not in expected:
            continue
        if supply_id in native:
            raise ValueError(f"Multiple ERPNext supplies match {supply_id}")
        native[supply_id] = supply

    updates = []
    for supply_id, preset in expected.items():
        supply = native.get(supply_id)
        if supply is None:
            raise ValueError(f"ERPNext material supply {supply_id} is missing. Seed the automotive scenario first.")
        if supply.get("item_code") != preset["item"]:
            raise ValueError(f"ERPNext material supply {supply_id} must reference the exact item {preset['item']}")
        clock, offset = material_availability(preset["available_at"], scenario)
        if offset != preset["available_s"]:
            raise ValueError(f"Scenario material supply {supply_id} has an inconsistent arrival time")
        if _current_clock(supply, scenario) != clock:
            if not isinstance(supply.get("modified"), str) or not supply["modified"].strip():
                raise ValueError(f"ERPNext material supply {supply_id} is missing its modified timestamp")
            updates.append((supply_id, supply, clock))
    return updates


def reset_material_arrivals(http, scenario):
    updates = _arrival_updates(http, scenario)
    for supply_id, before, clock in updates:
        name = before["name"]
        http.document("PUT", MATERIAL_SUPPLY, name, {"available_time": clock, "modified": before["modified"]})
        after = http.document("GET", MATERIAL_SUPPLY, name)
        identity = ("plant_namespace", "supply_id", "item_code")
        if _current_clock(after, scenario) != clock or any(after.get(key) != before[key] for key in identity):
            raise ValueError(f"ERPNext did not save the restored arrival time for {supply_id}")
    return tuple(supply_id for supply_id, _, _ in updates)


def reset_configured_arrivals(config, profile, scenario):
    runtime = config["runtime"]
    default = PROTOCOL["native_model"] if runtime.get(PROTOCOL["scenario_option"]) else None
    models = {PROTOCOL["native_model"], "flow_sequence"}
    if (scenario.get("planning_model") not in models
            or runtime.get("planning_model", default) not in models
            or scenario.get("plant_namespace") != runtime.get("plant_namespace")):
        raise ValueError("Reset requires an automotive runtime and a scenario for the same plant")
    return reset_material_arrivals(erp_client(config["erpnext"], profile["erpnext"]), scenario)
