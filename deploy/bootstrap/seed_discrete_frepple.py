"""Mirror the isolated plant's submitted routing and work orders in frePPLe."""

from datetime import timedelta
from urllib.parse import quote

from iuos.adapters.frepple_aps import FreppleApsAdapter

from .seed_automotive_frepple import _write
from .seed_config import rebuild_resource_hierarchy


def reset_schedule(credentials, plant):
    """Remove transactional data only. Keep reusable routing and resource masters."""
    prefix = plant + ":"
    aps = FreppleApsAdapter(credentials["base_url"], credentials["username"], credentials["password"],
                             order_prefix=prefix)
    for key in aps.fetch_bookings():
        if not key.startswith(prefix):
            raise ValueError("Unscoped manufacturing order reference")
        aps._detail("DELETE", key)
    for row in aps.rows("demand", {"name__startswith": prefix}):
        if row["name"].startswith(prefix) and row["customer"] == plant and row["location"] == plant:
            aps.request("DELETE", "/api/input/demand/" + quote(row["name"], safe="") + "/")
    if aps.fetch_bookings() or any(row["name"].startswith(prefix) for row in aps.rows("demand")):
        raise RuntimeError("Discrete plant reset left frePPLe transactions behind")


def seed_schedule(credentials, project, plant, stations, routing, orders, due):
    """stations maps workstation to role, routing maps operation to (role, duration_s)."""
    aps = FreppleApsAdapter(credentials["base_url"], credentials["username"], credentials["password"])
    resources = [{"name": f"{plant}:{station}", "source": plant, "location": plant, "category": role,
                  "maximum": 1, "constrained": True} for station, role in stations.items()]
    operations, loads = [], []
    for operation, (role, duration) in routing.items():
        name = f"{plant}:op:{operation}"
        operations.append({"name": name, "location": plant, "source": plant, "type": "fixed_time",
                           "duration": str(timedelta(seconds=duration)), "sizeminimum": 1, "sizemultiple": 1})
        eligible = sorted(station for station, group in stations.items() if group == role)
        if not eligible:
            raise ValueError(f"No resource for {operation}")
        for priority, station in enumerate(eligible, 1):
            loads.append({"operation": name, "resource": f"{plant}:{station}", "source": plant, "quantity": 1,
                          "priority": priority, "name": "line"})
    demands = [{"name": f"{plant}:{name}", "item": f"{plant}:product", "customer": plant, "location": plant,
                "quantity": qty, "status": "open", "due": due.isoformat()} for name, qty in orders.items()]
    _write(aps, (
        ("location", ("name",), [{"name": plant, "source": plant}]),
        ("customer", ("name",), [{"name": plant, "source": plant}]),
        ("item", ("name",), [{"name": f"{plant}:product", "source": plant}]),
        ("resource", ("name",), resources),
        ("operation", ("name",), operations),
        ("operationresource", ("operation", "resource"), loads),
        ("demand", ("name",), demands),
    ))
    rebuild_resource_hierarchy(project)
