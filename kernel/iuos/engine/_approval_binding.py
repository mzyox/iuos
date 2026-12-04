"""Approval identity and optimistic version requirements."""

from .st_codegen import plc_resources


def _token_binding(ticket):
    return (ticket.approval_id, ticket.change_digest, ticket.cert_id, ticket.epoch, ticket.expires_at_unix)


def _assert_versions(plan, graph, order_ids, resource_ids, include_plc):
    required = {f"{adapter}:{key}" for adapter in ("schedule", "execution") for key in order_ids}
    tokens = plan.version_tokens.keys() | graph.version_tokens.keys()
    required.update(key for key in tokens if key.startswith("inventory:"))
    required.update(tokens.intersection(f"order:{oid}" for oid in order_ids))
    if "planning:spec" in plan.version_tokens or "planning:spec" in graph.version_tokens:
        required.add("planning:spec")
    if include_plc:
        required.update(f"control:{rid}" for rid in plc_resources(plan, graph))
    for rid in resource_ids:
        for key in (f"control:{rid}", f"occupancy:{rid}"):
            if key in plan.version_tokens or key in graph.version_tokens:
                required.add(key)
    for key in sorted(required):
        if key not in plan.version_tokens or key not in graph.version_tokens:
            raise ValueError(f"Missing optimistic version: {key}")
        if plan.version_tokens[key] != graph.version_tokens[key]:
            raise ValueError(f"Stale optimistic version: {key}")
