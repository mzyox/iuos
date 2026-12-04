"""Identity of a single visit to a process operation."""


def default_instance_id(operation_id, unit_id="", visit_index=1):
    if type(visit_index) is not int or visit_index < 1:
        raise ValueError("visit_index must be a positive integer")
    if not isinstance(operation_id, str) or not isinstance(unit_id, str):
        raise ValueError("Operation and unit identifiers must be strings")
    base = operation_id
    if unit_id and not operation_id.endswith("/" + unit_id):
        base = f"{operation_id}/{unit_id}"
    return base if visit_index == 1 else f"{base}#{visit_index}"


class _DefaultId(str):
    """A derived ID follows its operation when dataclasses.replace changes a prototype."""


def initialize_instance(record):
    default = default_instance_id(record.operation_id, record.unit_id, record.visit_index)
    identifier = record.operation_instance_id
    if not isinstance(identifier, str) or not isinstance(record.route_version, str):
        raise ValueError("Operation instance and route version must be strings")
    if not identifier or isinstance(identifier, _DefaultId):
        object.__setattr__(record, "operation_instance_id", _DefaultId(default))


def instance_key(record):
    return record.order_id, record.operation_instance_id


def instance_fields(record):
    return {key: getattr(record, key) for key in ("operation_instance_id", "unit_id", "visit_index", "route_version")}


def same_instance(left, right):
    if (instance_key(left) != instance_key(right) or left.operation_id != right.operation_id
            or left.visit_index != right.visit_index or left.route_version != right.route_version):
        return False
    if left.unit_id == right.unit_id:
        return True
    # Early flow rows embedded the unit in the operation ID and omitted the separate unit field.
    return (not (left.unit_id and right.unit_id) and left.visit_index == 1 and not left.route_version
            and left.operation_instance_id == left.operation_id and left.operation_id.endswith("/" + (left.unit_id or right.unit_id)))


def instance_reference(operations, reference):
    """Resolve a catalog reference; an ambiguous definition requires a visit-specific ID."""
    if any(op.operation_instance_id == reference for op in operations):
        return reference
    ids = [op.operation_instance_id for op in operations if op.operation_id == reference]
    if len(ids) == 1:
        return ids[0]
    if ids:
        raise ValueError(f"Ambiguous operation reference {reference}")
    return reference


def order_reference(graph, order_id, operation_id):
    order = graph.orders.get(order_id)
    process = graph.processes.get(order.process_key) if order else None
    return order_id, instance_reference(process.operations, operation_id) if process else operation_id
