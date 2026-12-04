"""Run python -m deploy.bootstrap.seed_battery_ot prepare|check|reset with kernel on PYTHONPATH.

Reset cancels submitted ERPNext transactions and BOMs, preserving the native audit trail.
Reusable resource and warehouse masters remain. APS transactions and the dated outage are
removed, stock and reservations must be zero, and the discrete cell's OT map is restored.
"""

import argparse
from datetime import UTC, datetime, timedelta
import json

from iuos.adapters import build_native_adapters
from iuos.adapters.shift_erp import erp_client
from iuos.app.config import load_config, read_adapter_credentials

from . import battery_erp, battery_frepple
from .battery_ot_points import check_points, restore_points, seed_points, set_hot
from .battery_ot_profile import PLANT, PROFILE, SCENARIO, provision
from .seed_config import load_seed_config
from .seed_ot_profile import PROJECT


def clients():
    raw, keys = load_seed_config(PROFILE)
    scope = raw["runtime"]
    if (scope["compose_project"], scope["plant_namespace"], keys["erpnext"]["base_url"], keys["frepple"]["base_url"]) != (
            PROJECT, PLANT, "http://127.0.0.1:38080", "http://127.0.0.1:38085"):
        raise ValueError("Expected the dedicated battery validation profile")
    return erp_client(raw["erpnext"], keys["erpnext"]), keys["frepple"]


def receipt(erp, data):
    return battery_erp.receive(erp, SCENARIO, data)


def _check_route(process):
    ops = SCENARIO["operations"]
    by_id = {o.operation_id: o for o in process.operations}
    if set(by_id) != {spec["id"] for spec in ops}:
        raise RuntimeError("Unexpected operations on the submitted battery BOM")
    for spec in ops:
        op = by_id[spec["id"]]
        previous = max((r["sequence_id"] for r in ops if r["sequence_id"] < spec["sequence_id"]), default=None)
        dependencies = {r["id"] for r in ops if r["sequence_id"] == previous}
        params = spec.get("parameters", {})
        if (op.processing_s != spec["duration_s"] or op.required_roles != (spec["role"],)
                or op.required_capabilities != {spec["skill"]} or set(op.predecessor_ids) != dependencies
                or dict(op.parameters) != params or op.min_lag_s != params.get("min_lag_s", 0)):
            raise RuntimeError(f"Battery BOM process read-back failed at {op.operation_id}")


def _check_resources(schedule, anchor):
    expected = {r["resource_id"] for r in SCENARIO["resources"]}
    native = {r["name"] for r in schedule.rows("resource", {"location": PLANT}) if r["location"] == PLANT}
    resources = {r.resource_id: r for r in schedule.read_resources()}
    if native != {f"{PLANT}:{rid}" for rid in expected} or set(resources) != expected:
        raise RuntimeError("Battery frePPLe resources differ from the five configured workstations")
    outage = SCENARIO["outage"]
    window = tuple((datetime.fromisoformat(anchor) + timedelta(seconds=outage[k])).isoformat()
                   for k in ("start_s", "end_s"))
    for spec in SCENARIO["resources"]:
        row = resources[spec["resource_id"]]
        windows = (window,) if row.resource_id == outage["resource"] else ()
        if (row.role != spec["role"] or spec["skill"] not in row.capabilities
                or row.metrics["power_kw"] != spec["power_kw"] or row.unavailable_windows != windows):
            raise RuntimeError(f"Battery frePPLe resource or outage read-back failed at {row.resource_id}")


def check():
    clients()
    config = load_config(PROFILE)
    ports = build_native_adapters(config.raw_config, credential_fallback=read_adapter_credentials(config))
    for name in ("order", "process", "inventory", "execution", "schedule", "telemetry", "control"):
        health = getattr(ports, name).health()
        if not health.ready:
            raise RuntimeError(f"Battery {name} port: {health.detail}")
    orders = {r.order_id: r for r in ports.order.read_orders()}
    if sorted(r.due_s for r in orders.values()) != sorted(r["due_s"] for r in SCENARIO["orders"]):
        raise RuntimeError("Battery work orders or their deadlines differ")
    process, = ports.process.read_processes(sorted({r.process_id for r in orders.values()}))
    _check_route(process)
    anchor = config.raw_config["runtime"]["shift_started_at"]
    stock, _ = ports.inventory.read_snapshot(orders, {process.process_id: process}, {}, anchor, "UTC")
    expected = {(oid, r["operation"], r["item"], r["quantity"]) for oid in orders for r in SCENARIO["materials"]}
    if {(r.order_id, r.operation_id, r.item, r.quantity) for r in stock.requirements} != expected:
        raise RuntimeError("Battery stage material requirements differ")
    purchase = SCENARIO["purchase"]
    receipts = [(r.item, r.quantity, r.available_s) for r in stock.supplies]
    external = {r["item"]: r["quantity"] for r in SCENARIO["materials"]}
    wanted = [(r["item"], r["quantity"] - external[r["item"]], 0) for r in SCENARIO["opening_stock"]
              if r["warehouse"] == "raw"]
    wanted.append((purchase["item"], purchase["quantity"], purchase["arrival_day"] * 86400))
    if sorted(receipts) != sorted(wanted):
        raise RuntimeError(f"Unexpected opening stock, external reservations or outstanding supply: {receipts}")
    _check_resources(ports.schedule, anchor)
    return check_points()


def prepare(anchor=None):
    anchor = anchor or datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    if anchor.utcoffset() is None or anchor != anchor.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0):
        raise ValueError("Battery purchase dates and due seconds require UTC midnight as shift origin")
    anchor = anchor.astimezone(UTC)
    provision(anchor)
    erp, credentials = clients()
    try:
        battery_frepple.reset(credentials, SCENARIO)
        data = battery_erp.seed(erp, SCENARIO, anchor)
        battery_frepple.seed(credentials, SCENARIO, data, anchor)
        seed_points()
        check()
        return data
    except Exception as exc:
        try:
            reset()
        except Exception as cleanup:
            exc.add_note(f"Battery rollback also failed: {cleanup}")
        raise


def reset():
    if not PROFILE.is_file():
        provision()
    erp, credentials = clients()
    try:
        try:
            battery_frepple.reset(credentials, SCENARIO)
        finally:
            battery_erp.reset(erp, SCENARIO)
    finally:
        restore_points()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "check", "reset"))
    action = parser.parse_args().action
    result = {"prepare": prepare, "check": check, "reset": reset}[action]()
    print(f"{PLANT} {action} OK", json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
