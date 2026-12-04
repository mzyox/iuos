"""Seed and export the automotive planning snapshot through native services."""

from datetime import UTC, date, datetime, time
import json
from uuid import uuid4


def bootstrap_automotive(config, profile, scenario, output, *, seed):
    if __package__:
        from .seed_config import rebuild_resource_hierarchy
        from .seed_automotive_erp import expected_materials, seed_automotive_erp
        from .seed_automotive_frepple import seed_automotive_frepple
    else:
        from seed_config import rebuild_resource_hierarchy
        from seed_automotive_erp import expected_materials, seed_automotive_erp
        from seed_automotive_frepple import seed_automotive_frepple
    from iuos.adapters.shift_snapshot import NATIVE_FIELDS, read_shift_profile
    from iuos.domain.plant_time import plant_zone

    if seed:
        anchor = datetime.combine(date.fromisoformat(scenario["date"]), time.fromisoformat(scenario["shift_start"]),
                                  plant_zone(scenario["timezone"])).astimezone(UTC)
        orders = seed_automotive_erp(config["erpnext"], profile["erpnext"], scenario, anchor)
        seed_automotive_frepple(profile["frepple"], scenario, anchor, orders)
        rebuild_resource_hierarchy(config.get("runtime", {}).get("compose_project"))
    snapshot = read_shift_profile(config, profile, scenario["plant_namespace"])
    if seed:
        changed = sorted(key for key in NATIVE_FIELDS if snapshot[key] != scenario[key])
        if "materials" in scenario and snapshot.get("materials") != expected_materials(scenario["materials"]):
            changed.append("materials")
        if changed:
            raise ValueError(f"Automotive seed differs from native read-back: {', '.join(changed)}")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
