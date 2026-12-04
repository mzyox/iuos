"""Find undocumented extension fields using the active branches of the bundled schema."""


def unknown_fields(value, schema, path, definitions, accepts, field_path):
    parts = [schema]
    for part in parts:
        if "$ref" in part:
            parts.append(definitions[part["$ref"].split("/")[-1]])
        parts.extend(part.get("allOf", []))
        if "if" in part:
            parts.append(part.get("then" if accepts(value, part["if"], path) else "else", {}))
        parts.extend(branch for branch in part.get("anyOf", []) if accepts(value, branch, path))
    if isinstance(value, list):
        children = [p["items"] for p in parts if "items" in p]
        for i, child in enumerate(value):
            yield from unknown_fields(child, {"allOf": children}, f"{path}[{i}]", definitions, accepts, field_path)
    if isinstance(value, dict):
        fields = {k for p in parts for k in p.get("properties", {})}
        wildcard = [p["additionalProperties"] for p in parts if isinstance(p.get("additionalProperties"),dict)]
        for k, child in value.items():
            loc = field_path(path,k)
            branches = [p["properties"][k] for p in parts if k in p.get("properties", {})]
            if fields and k not in fields and not wildcard:
                yield loc
            else:
                yield from unknown_fields(child, {"allOf":branches or wildcard},loc,definitions,accepts,field_path)

