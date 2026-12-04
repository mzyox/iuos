"""Seed and read back the automotive shift's native frePPle planning data."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json

from iuos.adapters.shift_frepple import (
    LINE_FIELDS, duration_seconds, frepple_client, read_shift_frepple, scoped_rows,
)
from iuos.adapters.http_client import AdapterError


_DATE_FIELDS = {"startdate", "enddate", "due", "effective_start", "effective_end"}
_DURATION_FIELDS = {"duration", "maxlateness"}
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _instant(value):
    instant = datetime.fromisoformat(value)
    return instant.replace(tzinfo=UTC) if instant.tzinfo is None else instant.astimezone(UTC)


def _matches(key, actual, expected):
    if actual is None or expected is None:
        return actual is expected
    if key in _DURATION_FIELDS:
        return duration_seconds(actual) == duration_seconds(expected)
    if key in _DATE_FIELDS:
        return _instant(actual) == _instant(expected)
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        return Decimal(str(actual)) == Decimal(str(expected))
    if key == "description" and isinstance(expected, str) and expected.startswith("{"):
        return json.loads(actual) == json.loads(expected)
    return actual == expected


def _missing(aps, model, fields, records, *, absent_parents=()):
    expected = {tuple(row[field] for field in fields): row for row in records}
    remaining = set(expected)
    group = fields[0]
    groups = {key[0] for key in expected}.difference(absent_parents)
    for current in scoped_rows(aps, model, group, groups):
        identity = tuple(current[field] for field in fields)
        wanted = expected.get(identity)
        if identity not in remaining or not all(_matches(key, current.get(key), value)
                                                for key, value in wanted.items()):
            raise ValueError(f"Incompatible frePPle {model} row {identity!r}")
        remaining.remove(identity)
    return [row for identity, row in expected.items() if identity in remaining]


def _write(aps, batches):
    pending, new_names = [], {}
    for model, fields, rows in batches:
        # frePPle requires foreign-key filters to reference existing parent rows.
        missing = _missing(aps, model, fields, rows, absent_parents=new_names.get(fields[0], ()))
        pending.append((model, fields, rows, missing))
        if fields == ("name",):
            new_names[model] = {row["name"] for row in missing}
    for model, fields, expected, missing in pending:
        if not missing:
            continue
        # frePPle's bulk validator treats multiple rows with missing auto-generated IDs as duplicates.
        requests = (missing,) if fields == ("name",) else ([row] for row in missing)
        for rows in requests:
            try:
                aps.request("POST", f"/api/input/{model}/", body=rows)
            except AdapterError:
                # A concurrent seed or an interrupted response may have committed these rows.
                remaining = _missing(aps, model, fields, expected)
                if any(row in remaining for row in rows):
                    raise
        if _missing(aps, model, fields, expected):
            raise ValueError(f"frePPle did not retain the expected {model} rows")


def _setup_rows(plant, matrices):
    rows = []
    for stage, transitions in matrices.items():
        matrix = f"{plant}:setup:{stage}"
        pairs = sorted((origin, destination) for origin, targets in transitions.items() for destination in targets)
        for priority, (origin, destination) in enumerate(pairs, 1):
            rule = transitions[origin][destination]
            rows.append({"setupmatrix": matrix, "priority": priority, "fromsetup": origin,
                         "tosetup": destination, "duration": str(timedelta(seconds=rule["seconds"])),
                         "cost": rule["cost"], "resource": None})
    return rows


def _line_rows(plant, calendar, lines, matrices):
    resources, operations, loads = [], [], []
    for line, spec in lines.items():
        stage = spec["stage"]
        resource = f"{plant}:{line}"
        resources.append({"name": resource, "source": plant, "category": stage, "location": plant,
                          "type": "default", "maximum": 1, "maximum_calendar": None, "constrained": True,
                          "available": calendar, "setupmatrix": f"{plant}:setup:{stage}",
                          "setup": spec["initial_setup"], "description": json.dumps({
                              key: spec[key] for key in LINE_FIELDS if key in spec
                          }, sort_keys=True)})
        states = spec.get("bodies", sorted(matrices[stage]))
        for priority, state in enumerate(states, 1):
            name = f"{plant}:cycle:{line}:{state}"
            operations.append({"name": name, "source": plant, "type": "fixed_time", "location": plant,
                               "duration": str(timedelta(seconds=spec["cycle_s"])), "priority": priority,
                               "sizeminimum": 1, "sizemultiple": 1, "sizemaximum": 1})
            loads.append({"operation": name, "resource": resource, "source": plant,
                          "setup": state, "quantity": 1})
    return resources, operations, loads


def _dispatch_rows(plant, lines, vehicles):
    routes = {"raw": ("W", "P", "A"), "white": ("P", "A"), "painted": ("A",)}
    setup_field = {"W": "body", "P": "color", "A": "model"}
    operations, loads = [], []
    for vehicle in vehicles:
        for stage in routes[vehicle["initial"]]:
            candidates = sorted((spec["cycle_s"], line) for line, spec in lines.items()
                                if spec["stage"] == stage and (stage != "W" or vehicle["body"] in spec["bodies"]))
            name = f"{plant}:op:{stage}/{vehicle['id']}"
            if not candidates:
                raise ValueError(f"No eligible frePPLe resource for {name}")
            operations.append({"name": name, "source": plant, "location": plant, "type": "fixed_time",
                               "duration": str(timedelta(seconds=candidates[0][0])), "sizeminimum": 1,
                               "sizemultiple": 1, "sizemaximum": 1})
            for priority, (_, line) in enumerate(candidates, 1):
                # Loads sharing a name are alternate resources for the same requirement.
                loads.append({"operation": name, "resource": f"{plant}:{line}", "name": "line",
                              "priority": priority, "source": plant, "quantity": 1,
                              "setup": vehicle[setup_field[stage]]})
    return operations, loads


def seed_automotive_frepple(credentials, scenario, anchor, orders):
    """Install the scenario's plant-scoped master data and open order demand."""
    plant = scenario["plant_namespace"]
    calendar = f"{plant}:shift"
    anchor = anchor.astimezone(UTC)
    end = anchor + timedelta(seconds=scenario["horizon_s"])
    matrices = scenario["setup"]
    resources, operations, loads = _line_rows(plant, calendar, scenario["lines"], matrices)
    dispatch, alternatives = _dispatch_rows(plant, scenario["lines"], scenario.get("vehicles", ()))
    demand = [{"name": f"{plant}:{order['id']}", "description": orders[order["id"]], "item": f"{plant}:vehicle",
               "customer": plant, "location": plant, "status": "open", "maxlateness": "00:00:00",
               "due": (anchor + timedelta(seconds=order["due_s"])).isoformat(), "quantity": order["quantity"]}
              for order in scenario["orders"]]
    _write(frepple_client(credentials), (
        ("location", ("name",), [{"name": plant, "source": plant}]),
        ("customer", ("name",), [{"name": plant, "source": plant}]),
        ("item", ("name",), [{"name": f"{plant}:vehicle", "source": plant}]),
        ("calendar", ("name",), [{"name": calendar, "source": plant, "defaultvalue": 0}]),
        ("calendarbucket", ("calendar",), [{"calendar": calendar, "source": plant, "value": 1, "priority": 1,
                                             "startdate": anchor.isoformat(), "enddate": end.isoformat(),
                                             "starttime": "00:00:00", "endtime": "23:59:59",
                                             **dict.fromkeys(_WEEKDAYS, True)}]),
        ("setupmatrix", ("name",), [{"name": f"{plant}:setup:{stage}", "source": plant} for stage in matrices]),
        ("setuprule", ("setupmatrix", "priority"), _setup_rows(plant, matrices)),
        ("resource", ("name",), resources),
        ("operation", ("name",), operations + dispatch),
        ("operationresource", ("operation", "resource"), loads + alternatives),
        ("demand", ("name",), demand),
    ))
