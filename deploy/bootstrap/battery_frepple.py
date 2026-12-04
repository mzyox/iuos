"""Mirror native work orders, skills, energy and a dated maintenance window in frePPLe."""

from datetime import timedelta
import json

from iuos.adapters import FreppleApsAdapter

from .seed_automotive_frepple import _write
from .seed_discrete_frepple import reset_schedule, seed_schedule
from .seed_ot_profile import PROJECT


def _client(credentials, s):
    if credentials["base_url"] != "http://127.0.0.1:38085" or s["plant_namespace"] != "plant.default.battery":
        raise ValueError("Expected the battery schedule on the local validation instance")
    return FreppleApsAdapter(credentials["base_url"], credentials["username"], credentials["password"])


def seed(credentials, s, data, anchor):
    aps = _client(credentials, s)
    plant = s["plant_namespace"]
    outage = s["outage"]
    calendar = f"{plant}:maintenance"
    bucket = dict(calendar=calendar, source=plant, value=0, priority=1,
                  startdate=(anchor + timedelta(seconds=outage["start_s"])).isoformat(),
                  enddate=(anchor + timedelta(seconds=outage["end_s"])).isoformat())
    roles = {r["resource_id"]: r["role"] for r in s["resources"]}
    routing = {op["id"]: (op["role"], op["duration_s"]) for op in s["operations"]}
    resources, skills = [], []
    for row in s["resources"]:
        native = f"{plant}:{row['resource_id']}"
        resources.append(dict(name=native, source=plant, location=plant, category=row["role"], maximum=1,
                              constrained=True, available=calendar if row["resource_id"] == outage["resource"] else None,
                              description=json.dumps({"power_kw": row["power_kw"], "capabilities": [row["skill"]]})))
        skills.append(dict(resource=native, skill=row["skill"], source=plant))
    _write(aps, (
        ("location", ("name",), [{"name": plant, "source": plant}]),
        ("calendar", ("name",), [{"name": calendar, "source": plant, "defaultvalue": 1}]),
        ("calendarbucket", ("calendar",), [bucket]),
        ("skill", ("name",), [{"name": name} for name in sorted({r["skill"] for r in skills})]),
        ("resource", ("name",), resources),
        ("resourceskill", ("resource", "skill"), skills),
    ))
    seed_schedule(credentials, PROJECT, plant, roles, routing, {}, anchor)
    demands = [dict(name=f"{plant}:{oid}", customer=plant, location=plant, item=f"{plant}:product", quantity=1,
                    status="open", due=(anchor + timedelta(seconds=spec["due_s"])).isoformat())
               for oid, spec in zip(data["orders"], s["orders"], strict=True)]
    _write(aps, (("demand", ("name",), demands),))


def reset(credentials, s):
    aps = _client(credentials, s)
    plant = s["plant_namespace"]
    reset_schedule(credentials, plant)
    # Buckets are dated to this shift; leave the reusable calendar master in place.
    calendar = f"{plant}:maintenance"
    for row in list(aps.rows("calendarbucket", {"source": plant})):
        if row.get("source") == plant and row["calendar"] == calendar:
            aps.request("DELETE", f"/api/input/calendarbucket/{int(row['id'])}/")
    if any(r.get("source") == plant and r["calendar"] == calendar for r in aps.rows("calendarbucket", {"source": plant})):
        raise RuntimeError("Battery validation calendar window survived reset")
