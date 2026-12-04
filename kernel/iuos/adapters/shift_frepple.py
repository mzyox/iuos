"""Read shift cycle, resource, and setup master data from frePPle."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json

from iuos.domain.source_schema import COLUMNS

from .frepple_aps import FreppleApsAdapter
from .shift_erp import PROTOCOL


LINE_FIELDS = ("capacity", "max_run")


def frepple_client(credentials):
    return FreppleApsAdapter(credentials["base_url"], credentials.get("username", ""),
                             credentials.get("password", ""))


def duration_seconds(value):
    days, _, clock = value.rpartition(" ")
    hours, minutes, seconds = map(Decimal, clock.split(":"))
    return Decimal(days or 0) * 86400 + hours * 3600 + minutes * 60 + seconds


def _number(value):
    number = Decimal(str(value))
    if not number.is_finite() or number < 0 or number != number.to_integral_value():
        raise ValueError(f"Expected a nonnegative whole number in frePPle shift data: {value!r}")
    return int(number)


def scoped_rows(aps, model, field, values):
    names = set(values)
    if not names:
        return ()
    query = {f"{field}__in": ",".join(sorted(names))}
    return (row for row in aps.rows(model, query) if row.get(field) in names)


def _read_matrices(aps, plant):
    prefix = f"{plant}:setup:"
    stages = {row["name"]: row["name"].removeprefix(prefix)
              for row in aps.rows("setupmatrix", {"source": plant})
              if row.get("source") == plant and row["name"].startswith(prefix)}
    setup = {stage: {} for stage in stages.values()}
    for row in scoped_rows(aps, "setuprule", "setupmatrix", stages):
        stage = stages[row["setupmatrix"]]
        targets = setup[stage].setdefault(row["fromsetup"], {})
        if row["tosetup"] in targets:
            raise ValueError(f"Duplicate frePPle setup transition in {row['setupmatrix']}")
        targets[row["tosetup"]] = {"seconds": _number(duration_seconds(row["duration"])), "cost": _number(row["cost"])}
    return setup


def _read_lines(aps, plant, resources):
    prefix = f"{plant}:"
    operations = {row["name"]: row for row in aps.rows("operation", {"source": plant})
                  if row.get("source") == plant and row["name"].startswith(f"{plant}:cycle:")}
    loads = defaultdict(list)
    for row in scoped_rows(aps, "operationresource", "operation", operations):
        op = operations[row["operation"]]
        loads[row["resource"]].append((op["priority"], row["setup"], duration_seconds(op["duration"])))
    lines = {}
    for row in resources.result():
        if row.get("source") != plant or not row["name"].startswith(prefix):
            continue
        line = row["name"].removeprefix(prefix)
        stage = row["category"]
        if stage not in COLUMNS["attributes"]:
            raise ValueError(f"Unknown frePPle shift stage for {row['name']}")
        if row["setupmatrix"] != f"{plant}:setup:{stage}":
            raise ValueError(f"Unexpected frePPle setup matrix for {row['name']}")
        variants = sorted(loads[row["name"]])
        cycles = {cycle for _, _, cycle in variants}
        if len(cycles) != 1:
            raise ValueError(f"Expected one frePPle cycle duration for {row['name']}")
        cycle = _number(cycles.pop())
        if not cycle:
            raise ValueError(f"Expected a positive cycle duration for {row['name']}")
        metadata = json.loads(row["description"])
        if not isinstance(metadata, dict) or "capacity" not in metadata:
            raise ValueError(f"Missing frePPle capacity for {row['name']}")
        spec = {"stage": stage, "cycle_s": cycle, "initial_setup": row["setup"],
                **{key: _number(metadata[key]) for key in LINE_FIELDS if key in metadata}}
        if stage == PROTOCOL["capability_stage"]:
            if not spec.get("max_run"):
                raise ValueError(f"Expected a positive frePPle max_run for {row['name']}")
            spec[COLUMNS["capabilities"]] = [state for _, state, _ in variants]
        lines[line] = spec
    return lines


def read_shift_frepple(credentials, scenario, *, aps=None):
    """Read native capacity, cycle, and setup input for the shift planner."""
    plant = scenario["plant_namespace"]
    aps = aps or frepple_client(credentials)
    with ThreadPoolExecutor(max_workers=2) as pool:
        resources = pool.submit(tuple, aps.rows("resource", {"source": plant}))
        matrices = pool.submit(_read_matrices, aps, plant)
        lines = _read_lines(aps, plant, resources)
        setup = matrices.result()
    for name, line in lines.items():
        stage = line["stage"]
        if stage not in setup:
            raise ValueError(f"Missing frePPle shift setup matrix for {plant}:{stage}")
        if missing := {line["initial_setup"], *line.get(COLUMNS["capabilities"], ())} - setup[stage].keys():
            raise ValueError(f"Incomplete frePPle shift setup for {plant}:{name}, missing {', '.join(sorted(missing))}")
    for stage, transitions in setup.items():
        if any(targets.keys() != transitions.keys() for targets in transitions.values()):
            raise ValueError(f"Incomplete frePPle shift setup transitions for {plant}:{stage}")
    return {"lines": lines, "setup": setup}
