"""Store the automotive shift's orders, opening vehicles, and rules in ERPNext."""

from collections import defaultdict
from datetime import timedelta

from iuos.adapters.shift_erp import (
    DOCTYPES, MATERIAL_REQUIREMENT, MATERIAL_SUPPLY, OPENING_BUFFERS, ORDER, PROTOCOL, RULES, RULE_FIELDS,
    SHIFT_FIELDS, UNIT_ATTRIBUTES, UNIT_FIELDS, item_code, materials_from_erp_rows, read_erp_shift,
)
from iuos.adapters.shift_erp import erp_client as _client
from iuos.domain.plant_time import plant_zone

if __package__:
    from .seed_dispatch_erp import seed_dispatch_form, seed_dispatch_schema
else:
    from seed_dispatch_erp import seed_dispatch_form, seed_dispatch_schema


ASSEMBLY_WINDOW = DOCTYPES["window"]
OPENING_EVENT = DOCTYPES["opening"]
ORDER_ITEM = DOCTYPES["line"]
EDIT_PERMISSIONS = [{"role": "System Manager", "read": 1, "write": 1, "create": 1},
                    {"role": "Manufacturing Manager", "read": 1, "write": 1}]


def _seed_stack():
    if __package__:
        from . import seed_stack
    else:
        import seed_stack
    return seed_stack


def _field(name, fieldtype, **settings):
    return {"fieldname": name, "fieldtype": fieldtype, "label": name.replace("_", " ").title(), **settings}


def _order_fields(http, kind, after, fields):
    ensure = _seed_stack().erp_ensure
    for name, fieldtype, settings in fields:
        fieldname = "custom_iuos_" + name
        doc = ensure(http, "Custom Field", {"dt": kind, "fieldname": fieldname}, fieldtype=fieldtype,
                     label="IUOS " + name.replace("_", " ").title(), insert_after=after, no_copy=1, **settings)
        if doc["fieldtype"] != fieldtype or any((doc.get(key) or 0) != value
                                                for key, value in settings.items()):
            raise ValueError(f"ERPNext {kind}.{fieldname} does not match the automotive schema")
        after = fieldname


def _material_item_migration(schema):
    fields = schema["fields"]
    matches = [field for field in fields if field["fieldname"] == "item_code"]
    if schema.get("custom") and len(matches) == 1:
        item = matches[0]
        if item["fieldtype"] == "Link" and item.get("options") == "Item":
            return None
        if item["fieldtype"] == "Data" and not item.get("options"):
            return [{**item, "fieldtype": "Link", "options": "Item"} if field is item else field for field in fields]
    raise ValueError(f"ERPNext {schema['name']}.item_code does not match the automotive schema")


def _seed_material_schema(http, ensure):
    item = _field("item_code", "Link", options="Item", reqd=1, in_list_view=1)
    requirement = ensure(http, "DocType", {"name": MATERIAL_REQUIREMENT}, module="Selling", custom=1, istable=1,
                         fields=[_field("option_code", "Data", reqd=1, in_list_view=1), item,
                                 _field("quantity", "Int", reqd=1, in_list_view=1),
                                 _field("stage_code", "Select", options=PROTOCOL["issue_stage"], default=PROTOCOL["issue_stage"], reqd=1),
                                 _field("consume_point", "Select", options="start", default="start", reqd=1)])
    requirement_fields = _material_item_migration(requirement)
    supply = ensure(http, "DocType", {"name": MATERIAL_SUPPLY}, module="Selling", custom=1, istable=0,
                    track_changes=1, title_field="supply_id", search_fields="supply_id,item_code,source_doc",
                    fields=[_field("seed_key", "Data", unique=1, hidden=1), _field("plant_namespace", "Data", reqd=1),
                            _field("supply_id", "Data", reqd=1, in_list_view=1), item,
                            _field("quantity", "Int", reqd=1, in_list_view=1),
                            _field("available_time", "Time", reqd=1, in_list_view=1),
                            _field("source_doc", "Data", reqd=1, in_list_view=1)], permissions=EDIT_PERMISSIONS)
    supply_fields = _material_item_migration(supply)
    for schema, fields in ((requirement, requirement_fields), (supply, supply_fields)):
        if fields is None:
            continue
        changes = {"fields": fields}
        if modified := schema.get("modified"):
            changes["modified"] = modified
        updated = http.document("PUT", "DocType", schema["name"], changes)
        if _material_item_migration(updated) is not None:
            raise ValueError(f"ERPNext {schema['name']}.item_code was not migrated to Link(Item)")


def _seed_schema(http, *, materials):
    _order_fields(http, ORDER, "delivery_date", (
        ("order_id", "Data", {"read_only": 1, "in_list_view": 1}),
        ("due_s", "Int", {}),
        ("plant_namespace", "Data", {"hidden": 1}),
        ("seed_key", "Data", {"hidden": 1, "unique": 1}),
    ))
    _order_fields(http, ORDER_ITEM, "item_code", (
        (UNIT_FIELDS["id"], "Data", {"in_list_view": 1}),
        *((field, "Data", {}) for field in UNIT_ATTRIBUTES.values()),
        (UNIT_FIELDS["options"], "Small Text", {"description": "Enter one option on each line."}),
        (UNIT_FIELDS["initial"], "Select", {"options": "\n" + "\n".join(OPENING_BUFFERS)}),
        (UNIT_FIELDS["buffer"], "Select", {"options": "\n".join(OPENING_BUFFERS.values())}),
    ))
    ensure = _seed_stack().erp_ensure
    ensure(http, "DocType", {"name": ASSEMBLY_WINDOW}, module="Selling", custom=1, istable=1,
           fields=[_field("option_code", "Data", reqd=1, in_list_view=1),
                   _field("window_size", "Int", in_list_view=1),
                   _field("option_limit", "Int", in_list_view=1)])
    ensure(http, "DocType", {"name": OPENING_EVENT}, module="Selling", custom=1, istable=1,
           fields=[_field(UNIT_FIELDS["id"], "Data", reqd=1, in_list_view=1),
                   _field("buffer_code", "Select", options="\n".join(filter(None, OPENING_BUFFERS.values())), reqd=1, in_list_view=1),
                   _field("sales_order", "Link", options=ORDER, reqd=1, in_list_view=1),
                   _field("event_at_s", "Int", in_list_view=1)])
    fields = [_field("plant_namespace", "Data", reqd=1, unique=1, set_only_once=1),
              *[_field(name, "Int") for name in RULE_FIELDS],
              _field("assembly_windows", "Table", options=ASSEMBLY_WINDOW),
              _field("opening_buffer_events", "Table", options=OPENING_EVENT)]
    if materials:
        _seed_material_schema(http, ensure)
        material_field = _field("material_requirements", "Table", options=MATERIAL_REQUIREMENT)
        fields.append(material_field)
    schema = ensure(http, "DocType", {"name": RULES}, module="Selling", custom=1, track_changes=1,
                    autoname="field:plant_namespace", naming_rule="By fieldname", fields=fields,
                    permissions=EDIT_PERMISSIONS)
    if materials:
        _ensure_material_rule_field(http, schema, material_field)
    _order_fields(http, RULES, "plant_namespace", (
        (field, fieldtype, {}) for field, (_, fieldtype) in SHIFT_FIELDS.items()
    ))
    seed_dispatch_schema(http, ensure)
    seed_dispatch_form(http, ensure)


def _ensure_material_rule_field(http, schema, field):
    existing = next((row for row in schema["fields"] if row["fieldname"] == field["fieldname"]), None)
    if existing is None:
        http.document("PUT", "DocType", RULES, {"fields": [*schema["fields"], field]})
    elif existing["fieldtype"] != field["fieldtype"] or existing.get("options") != field["options"]:
        raise ValueError(f"ERPNext {RULES}.{field['fieldname']} does not match the automotive schema")


def _sales_defaults(http, scenario, anchor):
    ensure = _seed_stack().erp_ensure
    plant = scenario["plant_namespace"]
    country = scenario.get("country", "United States")
    company = ensure(http, "Company", {"company_name": scenario.get("company", "IUOS Native Lab")},
                     abbr=scenario.get("company_abbr", "IUOS"), default_currency=scenario.get("currency", "USD"),
                     country=country, chart_of_accounts="Standard")
    currency = company["default_currency"]
    price_list = ensure(http, "Price List", {"price_list_name": plant + " Selling"}, currency=currency,
                        selling=1, enabled=1)["name"]
    customer = ensure(http, "Customer", {"customer_name": plant + " Customer"}, customer_type="Company",
                      default_currency=currency, default_price_list=price_list)["name"]
    warehouse = ensure(http, "Warehouse", {"warehouse_name": plant + " Finished Vehicles",
                                           "company": company["name"]}, is_group=0)["name"]
    for model in sorted({vehicle["model"] for vehicle in scenario["vehicles"]}):
        ensure(http, "Item", {"item_code": item_code(plant, model)}, item_name=f"Vehicle Model {model}",
               item_group="All Item Groups", stock_uom="Nos", is_stock_item=1, valuation_rate=1)
    materials = scenario.get("materials", {})
    items = {row["item"] for table in ("requirements", "supplies") for row in materials.get(table, ())}
    for item in sorted(items):
        ensure(http, "Item", {"item_code": item}, item_name=item, item_group="All Item Groups", stock_uom="Nos",
               is_stock_item=1, valuation_rate=1)
    return {"company": company["name"], "customer": customer, "currency": currency, "conversion_rate": 1,
            "selling_price_list": price_list, "price_list_currency": currency, "plc_conversion_rate": 1,
            "transaction_date": anchor.date().isoformat(), "order_type": "Sales", "reserve_stock": 0,
            "set_warehouse": warehouse, "ignore_pricing_rule": 1, "ignore_default_payment_terms_template": 1}


def _sales_item(plant, vehicle, due_date, warehouse):
    return {"item_code": item_code(plant, vehicle["model"]), "qty": 1, "rate": 1, "uom": "Nos",
            "stock_uom": "Nos", "conversion_factor": 1, "delivery_date": due_date, "warehouse": warehouse,
            "description": f"{vehicle['id']} · Vehicle Model {vehicle['model']}",
            "custom_iuos_" + UNIT_FIELDS["id"]: vehicle["id"],
            **{"custom_iuos_" + field: vehicle[key] for key, field in UNIT_ATTRIBUTES.items()},
            "custom_iuos_" + UNIT_FIELDS["options"]: "\n".join(vehicle["options"]),
            "custom_iuos_" + UNIT_FIELDS["initial"]: vehicle["initial"],
            "custom_iuos_" + UNIT_FIELDS["buffer"]: OPENING_BUFFERS[vehicle["initial"]]}


def _group_vehicles(scenario):
    groups = defaultdict(list)
    for vehicle in scenario["vehicles"]:
        groups[vehicle["order"]].append(vehicle)
    quantities = {order["id"]: order["quantity"] for order in scenario["orders"]}
    if (len(quantities) != len(scenario["orders"]) or
            quantities != {order_id: len(vehicles) for order_id, vehicles in groups.items()}):
        raise ValueError("Automotive order quantities must match their vehicle counts")
    if len({vehicle["id"] for vehicle in scenario["vehicles"]}) != len(scenario["vehicles"]):
        raise ValueError("Automotive vehicle IDs must be unique")
    return groups


def _at_path(values, path):
    for key in path:
        values = values[key]
    return values


def _rule_values(scenario, native_ids):
    return {**{f"custom_iuos_{field}": scenario[key] for field, (key, _) in SHIFT_FIELDS.items()},
            **{name: _at_path(scenario, path) for name, path in RULE_FIELDS.items()},
            "assembly_windows": [{"option_code": entry["option"], "window_size": entry["window"],
                                  "option_limit": entry["limit"]} for entry in scenario["assembly_windows"]],
            "opening_buffer_events": [
                {UNIT_FIELDS["id"]: row["id"], "buffer_code": OPENING_BUFFERS[row["initial"]],
                 "sales_order": native_ids[row["order"]], "event_at_s": 0}
                for row in scenario["vehicles"] if OPENING_BUFFERS[row["initial"]]
            ]}


def expected_materials(materials):
    """Return configured material input in ERPNext read-back order."""
    if not materials["requirements"]:
        if materials["supplies"]:
            raise ValueError("Automotive material supplies require at least one material requirement")
        return None
    return {**materials, "supplies": sorted(materials["supplies"], key=lambda row: (row["available_s"], row["id"]))}


def _material_values(scenario):
    if "materials" not in scenario:
        return [], []
    materials = expected_materials(scenario["materials"])
    if materials is None:
        return [], []
    requirements = [{"option_code": row["option"], "item_code": row["item"], "quantity": row["quantity"],
                     "stage_code": row["stage"], "consume_point": row["consume_at"]}
                    for row in materials["requirements"]]
    supplies = [{"supply_id": row["id"], "item_code": row["item"], "quantity": row["quantity"],
                 "available_time": row["available_at"], "source_doc": row["source_doc"]}
                for row in materials["supplies"]]
    if materials_from_erp_rows(requirements, supplies, scenario) != materials:
        raise ValueError("Automotive material configuration must match the native shift clock and supply fields")
    return requirements, supplies


def seed_automotive_erp(config, credentials, scenario, anchor):
    """Create the editable planning records and return external order ID to Sales Order name."""
    groups = _group_vehicles(scenario)
    requirements, supplies = _material_values(scenario)
    plant = scenario["plant_namespace"]
    zone = plant_zone(scenario["timezone"])
    http = _client(config, credentials)
    ensure = _seed_stack().erp_ensure
    _seed_schema(http, materials=bool(requirements))
    defaults = _sales_defaults(http, scenario, anchor.astimezone(zone))
    native_ids = {}
    for order in scenario["orders"]:
        order_id = order["id"]
        due_date = (anchor + timedelta(seconds=order["due_s"])).astimezone(zone).date().isoformat()
        items = [_sales_item(plant, vehicle, due_date, defaults["set_warehouse"]) for vehicle in groups[order_id]]
        doc = ensure(http, ORDER, {"custom_iuos_seed_key": f"{plant}:{order_id}"}, **defaults,
                     custom_iuos_plant_namespace=plant, custom_iuos_order_id=order_id,
                     custom_iuos_due_s=order["due_s"], delivery_date=due_date, items=items)
        native_ids[order_id] = doc["name"]
    for supply in supplies:
        ensure(http, MATERIAL_SUPPLY, {"seed_key": f"{plant}:{supply['supply_id']}"}, plant_namespace=plant, **supply)
    values = _rule_values(scenario, native_ids)
    if requirements:
        values["material_requirements"] = requirements
    rules = ensure(http, RULES, {"plant_namespace": plant}, **values)
    missing = {field: values[field] for name in SHIFT_FIELDS if not rules.get(field := f"custom_iuos_{name}")}
    if requirements and not rules.get("material_requirements"):
        missing["material_requirements"] = requirements
    if missing:
        http.document("PUT", RULES, rules["name"], missing)
    actual = read_erp_shift(http, plant)
    expected = {key: sorted(scenario[key], key=lambda row: row["id"]) if key in {"orders", "vehicles"}
                else scenario[key] for key in actual if key != "materials"}
    if "materials" in scenario:
        expected["materials"] = expected_materials(scenario["materials"])
    for key, value in expected.items():
        if actual.get(key) != value:
            raise ValueError(f"ERPNext {key} does not match the automotive scenario for {plant}")
    return native_ids


def read_automotive_erp(config, credentials, scenario):
    """Read the automotive constraints and order state currently stored in ERPNext."""
    return read_erp_shift(_client(config, credentials), scenario["plant_namespace"])
