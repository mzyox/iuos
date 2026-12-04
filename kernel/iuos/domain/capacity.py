"""Instantaneous resource slots and cumulative shift output limits."""


FLOW_CAPACITY_MIGRATION = "flow_resource_capacity_to_shift_quota"


def positive_limit(value, name):
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def wire_capacity(view, resource):
    """Resolve one v1 resource. An explicit null quota means unlimited output."""
    capacity = positive_limit(resource.get("capacity", 1), "capacity")
    quota = resource.get("shift_quota")
    if quota is not None:
        positive_limit(quota, "shift_quota")
    plant = view["plant"]
    legacy = (view.get("protocol_version") == "1.0" and plant["planning_model"] == "flow_sequence"
              and plant.get("capacity_semantics") != "concurrent_v2" and "shift_quota" not in resource and capacity > 1)
    return (1, capacity, True) if legacy else (capacity, quota, False)
