"""Seed an isolated IUOS native stack from a declarative shift."""

import argparse
from base64 import b64decode
from datetime import UTC, datetime, time, timedelta
from io import BytesIO
import json
import os
from pathlib import Path
from shutil import rmtree
import sys
from uuid import uuid4
from zipfile import ZipFile

if __package__:
    from .compile_openplc import compile_bundle
    from .seed_automotive import bootstrap_automotive
else:
    from compile_openplc import compile_bundle
    from seed_automotive import bootstrap_automotive

ROOT = Path(__file__).resolve().parents[2]
NATIVE = ROOT / ".tmp/native"
DEFAULT_SCENARIO = ROOT / "deploy/scenarios/automotive_shift.json"
sys.path.insert(0, str(ROOT / "kernel"))

from iuos.adapters import (AdapterError, FreppleApsAdapter, UrllibHttpTransport,
                           erpnext_headers)
from iuos.adapters._openplc_program import OpenPlcProgramClient
from iuos.adapters.http_client import HttpClient
from iuos.adapters.shift_erp import PROTOCOL
from iuos.domain.plant_time import plant_zone, shift_origin

if __package__:
    from .reset_automotive_materials import reset_configured_arrivals
    from .reset_shift import reset_configured_shift
    from .seed_config import load_seed_config, rebuild_resource_hierarchy
    from .seed_erp_documents import erp_ensure, erp_list, erp_path, erp_submit
else:
    from reset_automotive_materials import reset_configured_arrivals
    from reset_shift import reset_configured_shift
    from seed_config import load_seed_config, rebuild_resource_hierarchy
    from seed_erp_documents import erp_ensure, erp_list, erp_path, erp_submit

IDLE_PROGRAM = "PROGRAM IdleCell\nVAR\n    Idle : BOOL;\nEND_VAR\nIdle := TRUE;\nEND_PROGRAM\n"


def find_compiler(explicit, section):
    command = section.get("compiler_command", ())
    configured = command[-1] if len(command) >= 3 and Path(command[-2]).name == "compile_openplc.py" else None
    override = explicit or os.environ.get("IUOS_STRUCPP_DIR")
    candidates = (override,) if override else (ROOT / ".tmp/strucpp", NATIVE / "strucpp", configured)
    for candidate in candidates:
        if candidate:
            path = Path(candidate).resolve()
            if (path / "dist/index.js").is_file() and (path / "src/runtime/include").is_dir():
                return path
    raise ValueError("STruC++ build missing. Set --compiler-dir or IUOS_STRUCPP_DIR, or build .tmp/strucpp.")


def read_plc_project(client, headers, status):
    try:
        data = client.http.request("GET", "/api/project-snapshot", headers=headers)
    except AdapterError as exc:
        if exc.status == 404 and status == "EMPTY":
            return IDLE_PROGRAM, b"", False
        raise
    blob = b64decode(data["contentBase64"], validate=True)
    with ZipFile(BytesIO(blob)) as snapshot:
        members = snapshot.namelist()
        source = snapshot.read("program.st").decode("utf-8")
        package = snapshot.read("program.zip") if "program.zip" in members else blob
    return source if source.strip() else IDLE_PROGRAM, package, "program.zip" in members


def seed_plc(config, credentials, compiler, *, run_lab=False):
    http = HttpClient(credentials["base_url"], transport=UrllibHttpTransport(config.get("verify_tls", True)))
    client = OpenPlcProgramClient(http, credentials.get("username", ""), credentials.get("password", ""), None)
    headers = client.authenticate()
    status = client.status(headers)
    if status not in {"EMPTY", "INIT", "RUNNING", "STOPPED"}:
        raise ValueError(f"Wait for OpenPLC to finish its current operation ({status}).")
    source, prior, paired = read_plc_project(client, headers, status)
    scratch = NATIVE / f"plc-seed-{uuid4().hex}"
    scratch.mkdir()
    try:
        source_path, prior_path, output = (scratch / name for name in ("program.st", "prior.zip", "program.zip"))
        source_path.write_bytes(source.encode("utf-8"))
        prior_path.write_bytes(prior)
        compile_bundle(compiler, source_path, prior_path, output)
        package = output.read_bytes()
    finally:
        rmtree(scratch)
    headers = client.authenticate()
    if client.status(headers) != status or read_plc_project(client, headers, status) != (source, prior, paired):
        raise ValueError("OpenPLC changed during compilation. Re-run seeding after it settles.")
    run = run_lab or status in {"EMPTY", "INIT", "RUNNING"}
    if not paired or prior != package:
        client.upload(headers, source, package, run)
    elif run and status != "RUNNING":
        client._resume(headers)


def seed_fields(http):
    for kind, fields in {
        "BOM": {"seed_key": "Data"},
        "Work Order": {"external_id": "Data", "due_minutes": "Int", "priority": "Int"},
        "Job Card": {"process_version": "Data"},
    }.items():
        for field, fieldtype in fields.items():
            erp_ensure(http, "Custom Field", {"dt": kind, "fieldname": "custom_iuos_" + field},
                       label="IUOS " + field.replace("_", " ").title(), fieldtype=fieldtype)


def erp_operations(http, process):
    rows, levels = [], {}
    for op in process["operations"]:
        name = op["operation_id"]
        parents = set(op.get("predecessor_ids", ()))
        level = max((levels[parent] for parent in parents), default=0) + 1
        if name in levels or parents != {key for key, value in levels.items() if value == level - 1}:
            raise ValueError(f"{process['process_id']} must declare operations in ERPNext sequence groups")
        levels[name] = level
        erp_ensure(http, "Operation", {"name": name})
        rows.append({"operation": name, "workstation_type": op["role"], "time_in_mins": op["duration_min"],
                     "fixed_time": 1, "sequence_id": level, "description": op.get("skill", "")})
    return rows


def seed_erp(config, credentials, scenario, anchor):
    http = HttpClient(credentials["base_url"], erpnext_headers(
        credentials.get("api_key", ""), credentials.get("api_secret", ""), config.get("site_host", "frontend")))
    seed_fields(http)
    company = scenario.get("company", "IUOS Native Lab")
    erp_ensure(http, "Company", {"company_name": company}, abbr=scenario.get("company_abbr", "IUOS"),
               default_currency=scenario.get("currency", "USD"), country=scenario.get("country", "United States"),
               chart_of_accounts="Standard")
    warehouses = {key: erp_ensure(http, "Warehouse", {"warehouse_name": f"{company} {key}", "company": company},
                                 is_group=0)["name"] for key in ("Raw", "WIP", "Finished")}
    for resource in scenario["resources"]:
        role, name = resource["role"], resource["resource_id"]
        erp_ensure(http, "Workstation Type", {"name": role}, workstation_type=role)
        erp_ensure(http, "Workstation", {"workstation_name": name}, workstation_type=role, production_capacity=1)
    raw = scenario.get("raw_item_id", scenario["plant_namespace"] + "-raw")
    products = {p["item_id"] for p in scenario["processes"]}
    for item in sorted(products | {raw}):
        erp_ensure(http, "Item", {"item_code": item}, item_name=item, item_group="All Item Groups",
                   stock_uom="Nos", is_stock_item=1, valuation_rate=1)
    processes = {}
    for process in scenario["processes"]:
        ops = erp_operations(http, process)
        bom = erp_ensure(http, "BOM", {"custom_iuos_seed_key": process["process_id"], "company": company},
                         item=process["item_id"], quantity=1, with_operations=1, is_active=1,
                         items=[{"item_code": raw, "qty": 1, "uom": "Nos", "stock_uom": "Nos", "rate": 1}],
                         operations=ops)
        processes[process["process_id"]] = (process["item_id"], erp_submit(http, "BOM", bom), ops)
    return seed_erp_orders(http, scenario, anchor, company, warehouses, processes)


def seed_erp_orders(http, scenario, anchor, company, warehouses, processes):
    order_ids = {}
    for order in scenario["orders"]:
        item, bom, ops = processes[order["process_id"]]
        due = anchor + timedelta(minutes=order["due_minute"])
        doc = erp_ensure(http, "Work Order", {"custom_iuos_external_id": order["external_id"], "company": company},
                         production_item=item, bom_no=bom, qty=order["quantity"], reserve_stock=0,
                         planned_start_date=anchor.strftime("%Y-%m-%d %H:%M:%S"),
                         expected_delivery_date=due.astimezone(plant_zone(scenario.get("timezone", "UTC"))).date().isoformat(),
                         custom_iuos_due_minutes=order["due_minute"], custom_iuos_priority=order.get("priority", 0),
                         source_warehouse=warehouses["Raw"], wip_warehouse=warehouses["WIP"],
                         fg_warehouse=warehouses["Finished"])
        name = erp_submit(http, "Work Order", doc)
        cards = [http.request("GET", erp_path("Job Card", row["name"]))["data"]
                 for row in erp_list(http, "Job Card", {"work_order": name})]
        if sorted(card["operation"] for card in cards if card["docstatus"] != 2) != sorted(
            op["operation"] for op in ops
        ):
            raise ValueError(f"ERPNext did not generate one active Job Card per operation for {name}")
        order_ids[order["external_id"]] = name
    return order_ids


def seed_frepple(credentials, scenario, anchor, orders):
    aps = FreppleApsAdapter(credentials["base_url"], credentials.get("username", ""), credentials.get("password", ""))
    label = scenario["plant_namespace"]

    def ensure(model, keys, **values):
        if not any(all(str(row.get(k)) == str(v) for k, v in keys.items()) for row in aps.rows(model, keys)):
            aps.request("POST", f"/api/input/{model}/", body=[{**keys, **values, "source": label}])

    ensure("location", {"name": label})
    ensure("customer", {"name": label})
    for calendar in scenario.get("calendars", ()):
        name = calendar["name"]
        ensure("calendar", {"name": name}, defaultvalue=1)
        ensure("calendarbucket", {"calendar": name, "starttime": time.fromisoformat(calendar["start"]).isoformat(),
                                  "endtime": time.fromisoformat(calendar["end"]).isoformat()}, value=1, priority=1)
    for resource in scenario["resources"]:
        name = resource["resource_id"]
        metrics = {key: resource[key] for key in ("power_kw", "cycle_time_min") if key in resource}
        ensure("resource", {"name": name}, category=resource["role"], location=label, maximum=1,
               maximum_calendar=resource.get("calendar"), description=json.dumps(metrics))
        for skill in resource["capabilities"]:
            ensure("skill", {"name": skill})
            ensure("resourceskill", {"resource": name, "skill": skill})
    rebuild_resource_hierarchy()
    items = {}
    for process in scenario["processes"]:
        item = items[process["process_id"]] = process["item_id"]
        ensure("item", {"name": item})
        for op in process["operations"]:
            ensure("operation", {"name": op["operation_id"]}, location=label, item=item,
                   type="fixed_time", duration=str(timedelta(minutes=op["duration_min"])))
    for order in scenario["orders"]:
        due = anchor + timedelta(minutes=order["due_minute"])
        ensure("demand", {"name": orders[order["external_id"]]}, location=label, customer=label,
               item=items[order["process_id"]], due=due.isoformat(), status="open", quantity=order["quantity"])


def seed_fuxa(credentials, scenario):
    key = credentials.get("api_key")
    http = HttpClient(credentials["base_url"], {"x-api-key": key} if key else None)
    user, password = credentials.get("username"), credentials.get("password")
    headers = {}
    if user and password:
        token = http.request("POST", "/api/signin", body={"username": user, "password": password})["data"]["token"]
        headers["x-access-token"] = token
    plugins = http.request("GET", "/api/plugins", headers=headers)
    modbus = next(plugin for plugin in plugins if plugin["name"] == "modbus-serial")
    if not modbus.get("current"):
        http.request("POST", "/api/plugins", headers=headers,
                     body={"params": {**modbus, "version": "8.0.19"}}, timeout=180)
    project = http.request("GET", "/api/project", headers=headers)
    devices = dict(project.get("devices") or {})
    control = scenario["control"]
    address = control.get("start_addr", 0) + 1
    fields = scenario["telemetry_tags"]
    for resource in scenario["resources"]:
        name = resource["resource_id"]
        device_id = "iuos-" + name
        tags = {}
        for field in fields:
            tag_id = f"{device_id}-{field}"
            tags[tag_id] = {"id": tag_id, "name": field, "type": "UInt16",
                            "memaddress": "400000", "address": str(address)}
            address += 1
        devices[device_id] = {"id": device_id, "name": name, "type": "ModbusTCP", "enabled": True, "polling": 500,
                              "property": {"address": control.get("fuxa_endpoint", "openplc:502"),
                                           "slaveid": str(control.get("unit_id", 1)), "timeout": 2000},
                              "tags": tags}
    if devices != project.get("devices"):
        http.request("POST", "/api/project", headers=headers, body={**project, "devices": devices})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--install-mes", action="store_true")
    mode.add_argument("--seed-openplc-snapshot", action="store_true")
    mode.add_argument("--seed-scenario", "--scenario", nargs="?", type=Path, const=DEFAULT_SCENARIO)
    mode.add_argument("--export-scenario", type=Path, metavar="OUTPUT",
                      help="read the automotive scenario from ERPNext and frePPle")
    mode.add_argument("--reset-materials", nargs="?", type=Path, const=DEFAULT_SCENARIO,
                      help="restore the scenario's arrival times in ERPNext")
    mode.add_argument("--reset-dispatches", nargs="?", type=Path, const=DEFAULT_SCENARIO,
                      help="restore opening arrivals and remove this plant's IUOS dispatch records")
    parser.add_argument("--config", type=Path, default=ROOT / "iuos.toml")
    parser.add_argument("--compiler-dir", type=Path)
    args = parser.parse_args()
    config, profile = load_seed_config(args.config)
    runtime = config["runtime"]
    if args.install_mes:
        from iuos.adapters.shift_erp import erp_client
        from seed_dispatch_erp import seed_dispatch_form, seed_dispatch_schema
        erp = erp_client(config["erpnext"], profile["erpnext"])
        seed_dispatch_schema(erp, erp_ensure)
        seed_dispatch_form(erp, erp_ensure)
        return
    if args.export_scenario:
        bootstrap_automotive(config, profile, {"plant_namespace": runtime["plant_namespace"]},
                             args.export_scenario, seed=False)
        print(f"Automotive snapshot exported to {args.export_scenario}")
        return
    configured_scenario = runtime.get(PROTOCOL["scenario_option"])
    path = args.reset_materials or args.reset_dispatches or args.seed_scenario
    if configured_scenario and path == DEFAULT_SCENARIO:
        path = args.config.parent / configured_scenario
    scenario = json.loads(path.read_text(encoding="utf-8-sig")) if path else None
    if args.reset_dispatches:
        reset_configured_shift(config, profile, scenario)
        return
    if args.reset_materials:
        updated = reset_configured_arrivals(config, profile, scenario)
        print(f"Restored material arrivals: {', '.join(updated)}"
              if updated else "Material arrivals already match the scenario.")
        return
    if scenario and scenario.get("planning_model") in (PROTOCOL["native_model"], "flow_sequence"):
        output = NATIVE / "automotive-shift.json"
        bootstrap_automotive(config, profile, scenario, output, seed=True)
        print(f"Automotive snapshot exported to {output}")
        return
    if scenario:
        timezone = scenario.get("timezone", "UTC")
        clock = time.fromisoformat(scenario["shift_start"])
        if (timezone, clock) != (config["runtime"].get("timezone", "UTC"), time.fromisoformat(config["runtime"]["shift_start"])):
            parser.error("Scenario timezone and shift_start must match the runtime plant calendar")
    compiler = find_compiler(args.compiler_dir, config["openplc"])
    NATIVE.mkdir(parents=True, exist_ok=True)
    if scenario:
        anchor = shift_origin(datetime.now(UTC), scenario["shift_start"], timezone)
        orders = seed_erp(config["erpnext"], profile["erpnext"], scenario, anchor)
        seed_frepple(profile["frepple"], scenario, anchor, orders)
        profile["erpnext"]["work_orders"] = list(orders.values())
    seed_plc(config["openplc"], profile["openplc"], compiler, run_lab=scenario is not None)
    if scenario:
        seed_fuxa(profile["fuxa"], scenario)
        profile["openplc"]["compiler_dir"] = str(compiler)
        candidate = NATIVE / f"connections-{uuid4().hex}.json"
        candidate.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
        candidate.replace(NATIVE / "connections.json")
    print("Native scenario seeded." if scenario else "OpenPLC snapshot seeded.")


if __name__ == "__main__":
    main()
