"""Read-only projection of a native single-model plant on the v1.1 endpoint."""
from urllib.parse import parse_qs

from iuos.adapters.shift_erp import PROTOCOL
from southbound_kit.mock_receiver.validation import validate_wire
from southbound_kit.mock_receiver.wire import digest


def _description(service):
    health = service.health()
    model = service.config.planning_model
    rows = []
    for name, caps in health["declared_capabilities"].items():
        caps.update(write=False, version_conflict=False, compensate=False)
        if name in ("aps_schedule", "mes_execution", "plc_control"):
            target = name.split("_", 1)[1]
            rows.append(dict(target=target, read=caps["read"], write=False, readback=False,
                             compensate=False, ready=caps["read"] and health["domains"][target]["ready"]))
    health.update(protocol_version="1.1", schema_version="1.1", target_capabilities=rows,
                  planning_models=[PROTOCOL["model_aliases"].get(model, model)])
    return validate_wire("1.1", "health", health)


def read_v11(service, method, parts):
    if method != "GET":
        raise PermissionError("No v1.1 target has native write acceptance")
    route = parts.path.removeprefix("/api/adapter/v1.1/")
    if parse_qs(parts.query, keep_blank_values=True) not in ({}, {"bypass_cache": ["true"]}):
        raise ValueError("Only complete uncached v1.1 cuts are supported")
    if route == "health":
        return _description(service)
    if route != "snapshot":
        raise LookupError("Unknown v1.1 operation")
    view = dict(service.snapshot())
    view.pop("conformance", None)
    view.pop("snapshot_id")
    view.update(protocol_version="1.1", schema_version="1.1")
    if "buffer_events" in view:
        view["buffer_events"] = [dict(event, protocol_version="1.1", schema_version="1.1")
                                 for event in view["buffer_events"]]
    view["snapshot_id"] = digest(view)
    return validate_wire("1.1", "snapshot", view)
