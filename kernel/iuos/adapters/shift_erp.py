"""Read the shift's current orders, units, and rules from ERPNext."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, time
from decimal import Decimal, InvalidOperation

from iuos.domain.shift_time import material_availability
from iuos.domain.plant_time import plant_zone
from iuos.domain.source_schema import COLUMNS, load_schema

from ._frappe import FrappeClient
from .http_client import UrllibHttpTransport


PROTOCOL = load_schema("shift_protocol.json")
DOCTYPES = PROTOCOL["doctypes"]
RULES = DOCTYPES["rules"]
ORDER = DOCTYPES["order"]
MATERIAL_REQUIREMENT = DOCTYPES["requirement"]
MATERIAL_SUPPLY = DOCTYPES["supply"]
OPENING_BUFFERS = PROTOCOL["opening_buffers"]
SHIFT_FIELDS = PROTOCOL["calendar_fields"]
RULE_FIELDS = PROTOCOL["rules"]
UNIT_FIELDS = PROTOCOL["unit_fields"]
UNIT_ATTRIBUTES = PROTOCOL["unit_attributes"]


def erp_client(config, credentials):
    return FrappeClient(credentials["base_url"], credentials.get("api_key", ""), credentials.get("api_secret", ""),
                        config.get("site_host", "frontend"), UrllibHttpTransport(config.get("verify_tls", True)))


def item_code(plant, model):
    return f"{plant}-{model}"


def _list_docs(http, kind, filters):
    criteria = [(field, "=", value) for field, value in filters.items()]
    return [http.document("GET", kind, row["name"]) for row in http.list(kind, ["name"], criteria)]


def _required_rule(doc, field):
    value = doc.get(field)
    if value is None or value == "":
        raise ValueError(f"ERPNext {RULES} {doc['name']} is missing {field}")
    return value


def _integer(value, field):
    if type(value) is int:
        return value
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"ERPNext {field} requires an integer") from exc
    if not number.is_finite() or number != number.to_integral_value():
        raise ValueError(f"ERPNext {field} requires an integer")
    return int(number)


def _read_calendar(doc):
    fields = {key: _required_rule(doc, f"custom_iuos_{field}") for field, (key, _) in SHIFT_FIELDS.items()}
    try:
        date.fromisoformat(fields["date"])
        start = time.fromisoformat(fields["shift_start"])
        plant_zone(fields["timezone"])
        if start.tzinfo is not None or start.microsecond:
            raise ValueError("Shift start must be local time in whole seconds")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid ERPNext shift calendar in {RULES} {doc['name']}: {exc}") from exc
    return fields


def _read_rules(http, plant):
    docs = _list_docs(http, RULES, {"plant_namespace": plant})
    if len(docs) != 1:
        raise ValueError(f"Expected one ERPNext {RULES} document for {plant}, found {len(docs)}")
    doc = docs[0]
    rules = _read_calendar(doc)
    for name, path in RULE_FIELDS.items():
        target = rules
        for part in path[:-1]:
            target = target.setdefault(part, {})
        target[path[-1]] = _integer(_required_rule(doc, name), name)
    rules[COLUMNS["caps"]] = [
        {"option": entry["option_code"], "window": _integer(entry["window_size"], "window_size"),
         "limit": _integer(entry["option_limit"], "option_limit")} for entry in doc.get(COLUMNS["caps"], ())
    ]
    events = {}
    for row in doc.get("opening_buffer_events", ()):
        unit_id = row[UNIT_FIELDS["id"]]
        if (unit_id in events or _integer(row["event_at_s"], "event_at_s") != 0 or not row["buffer_code"]
                or row["buffer_code"] not in OPENING_BUFFERS.values()):
            raise ValueError(f"Invalid ERPNext opening buffer event for {unit_id}")
        events[unit_id] = (row["sales_order"], row["buffer_code"])
    if requirements := doc.get("material_requirements"):
        fields = ("plant_namespace", "supply_id", "item_code", "quantity", "available_time", "source_doc")
        supplies = http.list(MATERIAL_SUPPLY, fields, (("plant_namespace", "=", plant),))
        rules["materials"] = materials_from_erp_rows(
            requirements, (row for row in supplies if _material_text(row, "plant_namespace") == plant), rules,
        )
    return rules, events


def _material_text(row, field):
    value = row.get(field)
    if not isinstance(value, str) or not (value := value.strip()):
        raise ValueError(f"ERPNext shift material requires a nonempty {field}")
    return value


def _material_quantity(row):
    value = row.get("quantity")
    if type(value) is not int or value < 1:
        raise ValueError("ERPNext shift material quantity must be a positive integer")
    return value


def _read_requirements(rows):
    requirements = []
    seen = set()
    for row in rows:
        option, item = _material_text(row, "option_code"), _material_text(row, "item_code")
        stage, consume_at = _material_text(row, "stage_code"), _material_text(row, "consume_point")
        if stage != PROTOCOL["issue_stage"] or consume_at != "start":
            raise ValueError(f"ERPNext material {item} for option {option} must be consumed at the configured stage start")
        if (option, item) in seen:
            raise ValueError(f"Duplicate ERPNext material {item} requirement for option {option}")
        seen.add((option, item))
        requirements.append({"option": option, "item": item, "quantity": _material_quantity(row),
                             "stage": stage, "consume_at": consume_at})
    return requirements


def _read_supplies(rows, calendar):
    supplies = []
    seen = set()
    for row in rows:
        supply_id = _material_text(row, "supply_id")
        if supply_id in seen:
            raise ValueError(f"Duplicate ERPNext shift material supply ID {supply_id}")
        seen.add(supply_id)
        try:
            clock, offset = material_availability(row.get("available_time"), calendar)
        except ValueError as exc:
            raise ValueError(f"ERPNext material supply {supply_id} has invalid available_time: {exc}") from exc
        supplies.append({"id": supply_id, "item": _material_text(row, "item_code"),
                         "quantity": _material_quantity(row), "available_at": clock, "available_s": offset,
                         "source_doc": _material_text(row, "source_doc")})
    return sorted(supplies, key=lambda supply: (supply["available_s"], supply["id"]))


def materials_from_erp_rows(requirements, supplies, calendar):
    """Map native material rows to validated shift input."""
    return {"requirements": _read_requirements(requirements), "supplies": _read_supplies(supplies, calendar)}


def _read_unit(plant, order_id, row):
    code = row["item_code"]
    unit_id = row["custom_iuos_" + UNIT_FIELDS["id"]]
    state = row["custom_iuos_" + UNIT_FIELDS["initial"]]
    prefix = item_code(plant, "")
    if (not code.startswith(prefix) or len(code) <= len(prefix) or
            state not in OPENING_BUFFERS or (row.get("custom_iuos_" + UNIT_FIELDS["buffer"]) or "") != OPENING_BUFFERS[state] or
            _integer(row["qty"], "qty") != 1 or not unit_id):
        raise ValueError(f"ERPNext unit {unit_id} does not match a one-unit shift profile")
    option_lines = (row.get("custom_iuos_" + UNIT_FIELDS["options"]) or "").splitlines()
    return {"id": unit_id, "order": order_id, PROTOCOL["item_attribute"]: code.removeprefix(prefix),
            **{key: row["custom_iuos_" + field] for key, field in UNIT_ATTRIBUTES.items()},
            "options": [option for line in option_lines if (option := line.strip())], "initial": state}


def read_erp_shift(http, plant):
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_list_docs, http, ORDER, {"custom_iuos_plant_namespace": plant})
        rules, events = _read_rules(http, plant)
        documents = pending.result()
    orders, units = [], []
    for doc in documents:
        order_id = doc["custom_iuos_order_id"]
        items = doc["items"]
        quantity = _integer(doc["total_qty"], "total_qty")
        if doc["docstatus"] == 2 or not items or quantity != len(items):
            raise ValueError(f"ERPNext Sales Order {doc['name']} does not match an open shift order")
        orders.append({"id": order_id, "quantity": quantity, "due_s": _integer(doc["custom_iuos_due_s"], "due_s")})
        for row in items:
            unit = _read_unit(plant, order_id, row)
            buffer_code = OPENING_BUFFERS[unit["initial"]]
            expected = (doc["name"], buffer_code) if buffer_code else None
            if events.pop(unit["id"], None) != expected:
                raise ValueError(f"ERPNext opening buffer event does not match unit {unit['id']}")
            units.append(unit)
    if events:
        raise ValueError(f"ERPNext opening buffer events reference unknown units: {sorted(events)}")
    if not orders or len({order["id"] for order in orders}) != len(orders):
        raise ValueError(f"Expected distinct ERPNext shift order IDs for {plant}")
    if len({unit["id"] for unit in units}) != len(units):
        raise ValueError(f"Expected distinct ERPNext shift unit IDs for {plant}")
    return {"orders": sorted(orders, key=lambda row: row["id"]),
            COLUMNS["units"]: sorted(units, key=lambda row: row["id"]), **rules}


def read_shift_erp(config, credentials, scenario):
    """Read the shift constraints and order state currently stored in ERPNext."""
    return read_erp_shift(erp_client(config, credentials), scenario["plant_namespace"])
