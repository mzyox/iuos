"""Independent evaluation of protocol operation definitions and routed visits."""

from iuos.domain.fidelity import FidelityError
from iuos.domain.instances import default_instance_id


def identity(row):
    visit = row.get("visit_index", 1)
    unit = row.get("unit_id", "")
    ident = row.get("operation_instance_id") or default_instance_id(row["operation_id"], unit, visit)
    return dict(operation_instance_id=ident, unit_id=unit, visit_index=visit, route_version=row.get("route_version", ""))


def operation(row):
    return dict(operation_id=row["operation_id"], **identity(row), duration_s=row["duration_s"], min_lag_s=row["min_lag_s"],
                predecessor_ids=sorted(row["predecessor_ids"]), required_roles=sorted(row["required_roles"]),
                required_capabilities=sorted(row["required_capabilities"]), parameters=row["parameters"])


def catalog(view):
    definitions = {}
    for row in view["processes"]["operations"]:
        ident = identity(row)["operation_instance_id"]
        if ident in definitions:
            raise FidelityError("Duplicate operation descriptor", missing_constraints=({"operation_instance_id": ident},))
        definitions[ident] = operation(row)
    return definitions


def routed(definitions, unit):
    bindings = unit.get("operation_instances")
    seen, chain, used = {}, [], set()
    for i, ref in enumerate(unit["route"]):
        binding = bindings[i] if bindings is not None else {}
        referenced = definitions.get(ref, {})
        physical = binding.get("operation_id", referenced.get("operation_id", ref))
        seen[physical] = seen.get(physical, 0) + 1
        explicit = bool(referenced and ref != physical)
        visit = binding.get("visit_index", referenced["visit_index"] if explicit else seen[physical])
        options = [d for d in definitions.values() if d["operation_id"] == physical and d["unit_id"] in ("", unit["unit_id"])]
        matches = [d for d in options if d["visit_index"] == visit]
        entry = referenced if explicit else (matches[0] if len(matches) == 1 else None)
        if entry is None and len(options) == 1:
            entry = options[0]
        if not entry or entry["operation_id"] != physical:
            raise FidelityError("Undefined route entry", missing_constraints=({"route": ref},))
        chain.append((entry, binding, visit))
        used.add(entry["operation_instance_id"])
    visits, latest = {}, {}
    reentry = any(count > 1 for count in seen.values())
    for entry, binding, visit in chain:
        op = entry["operation_id"]
        uid = binding.get("unit_id", entry["unit_id"] or (unit["unit_id"] if bindings is not None or reentry else ""))
        original = default_instance_id(op, entry["unit_id"], entry["visit_index"])
        assumed = entry["operation_instance_id"] if entry["operation_instance_id"] != original and entry["visit_index"] == visit else default_instance_id(op, uid, visit)
        ident = binding.get("operation_instance_id", assumed)
        pred = {latest.get(p, p) for p in entry["predecessor_ids"]}
        if reentry and visits:
            pred.add(next(reversed(visits)))
        if ident in visits:
            raise FidelityError("Duplicate route identity", missing_constraints=({"operation_instance_id": ident},))
        visits[ident] = {**entry, "operation_instance_id": ident, "unit_id": uid, "visit_index": visit,
                         "route_version": binding.get("route_version", unit.get("route_version", entry["route_version"])),
                         "predecessor_ids": sorted(pred)}
        latest[op] = ident
    return visits, used
