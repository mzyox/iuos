"""Integer claims on physical receipt lots, with an assumption per consumption event."""

from collections import defaultdict, deque
from dataclasses import dataclass


@dataclass(frozen=True)
class Issue:
    demand_id: str
    order_id: str
    operation_id: str
    operation_instance_id: str
    unit_id: str
    item: str
    warehouses: tuple
    quantity: int
    consume_at: str
    instant: object

    @property
    def key(self):
        return self.demand_id, self.order_id, self.operation_instance_id


@dataclass(frozen=True)
class Lot:
    id: str
    item: str
    warehouse: str
    available_s: int
    quantity: int
    order_id: str
    operation_id: str
    source_doc: str = ""
    available_at: str = ""

    def matches(self, issue):
        return (self.item == issue.item and self.warehouse in issue.warehouses
                and (not self.order_id or self.order_id == issue.order_id)
                and (not self.operation_id or self.operation_id == issue.operation_id))


def constrain_lots(model, issues, lots, assume, family):
    issues = sorted(issues, key=lambda row: row.key)
    lots = sorted(lots, key=lambda s: s.id)
    if len({d.key for d in issues}) != len(issues) or len({s.id for s in lots}) != len(lots):
        raise ValueError("Duplicate demand instance or material supply ID")
    claims = defaultdict(list)
    timings = {}
    for d in issues:
        if type(d.quantity) is not int or d.quantity <= 0 or d.consume_at not in ("start", "end"):
            raise ValueError(f"Invalid material quantity or consume_at for {d.key}")
        active = assume(family, d.item, demand_id=d.demand_id, order_id=d.order_id,
                        operation_instance_id=d.operation_instance_id, required_qty=d.quantity)
        allocated = []
        for s in lots:
            if not s.matches(d):
                continue
            name = f"lot/{d.key}/{s.id}"
            y = model.new_int_var(0, min(d.quantity, s.quantity), name)
            b = model.new_bool_var(name + "/active")
            model.add(y >= 1).only_enforce_if(b)
            model.add(y == 0).only_enforce_if(~b)
            if s.id not in timings:
                timings[s.id] = assume(family, s.id, item=s.item, warehouse=s.warehouse,
                                       available_s=s.available_s, quantity=s.quantity)
            model.add(d.instant >= s.available_s).only_enforce_if([b, timings[s.id]])
            allocated.append(y)
            claims[s.id].append(y)
        model.add(sum(allocated) == d.quantity).only_enforce_if(active)
    for s in lots:
        model.add(sum(claims[s.id]) <= s.quantity)
    return issues, lots


def _augment(residual, source, sink):
    parents = {source: None}
    queue = deque([source])
    while queue and sink not in parents:
        node = queue.popleft()
        for following, available in residual[node].items():
            if available > 0 and following not in parents:
                parents[following] = node
                queue.append(following)
    if sink not in parents:
        return 0
    path = []
    node = sink
    while node != source:
        prior = parents[node]
        path.append((prior, node))
        node = prior
    quantity = min(residual[a][b] for a, b in path)
    for a, b in path:
        residual[a][b] -= quantity
        residual[b][a] += quantity
    return quantity


def match_receipts(issues, lots, seconds):
    """Canonical integral witness for fixed consumption seconds, independent of CP worker order."""
    residual = defaultdict(dict)
    source, sink = -2, -1

    def edge(a, b, quantity):
        residual[a][b] = quantity
        residual[b][a] = 0

    n = len(issues)
    for j, s in enumerate(lots, n):
        edge(j, sink, s.quantity if s.order_id or s.operation_id else 0)
    for i, (d, time) in enumerate(zip(issues, seconds, strict=True)):
        edge(source, i, d.quantity)
        available = []
        for j, s in enumerate(lots, n):
            if s.matches(d) and s.available_s <= time:
                available.append((j, s))
        room = defaultdict(int)
        for _, s in available:
            room[s.warehouse] += s.quantity
        available.sort(key=lambda pair: (not bool(pair[1].order_id), not bool(pair[1].operation_id),
                                         room[pair[1].warehouse] < d.quantity, pair[1].warehouse, pair[1].id))
        for j, s in available:
            edge(i, j, min(d.quantity, s.quantity))
    # Exhaust confirmed reservations first, including exchanges between competing
    # eligible orders. Open unreserved capacity only for the remaining demand.
    while _augment(residual, source, sink):
        pass
    for j, s in enumerate(lots, n):
        if not s.order_id and not s.operation_id:
            residual[j][sink] = s.quantity
    while _augment(residual, source, sink):
        pass
    return [(i, j - n, quantity) for j in range(n, n + len(lots))
            for i, quantity in residual[j].items() if i >= 0 and quantity]


def materialize_lots(inputs, solver):
    issues, lots = inputs
    seconds = [solver.value(d.instant) for d in issues]
    witness = []
    allocations = match_receipts(issues, lots, seconds)
    if sum(value for _, _, value in allocations) != sum(d.quantity for d in issues):
        raise ValueError("Could not reconstruct the solver's feasible lot allocation")
    for i, j, value in sorted(allocations):
        d, s = issues[i], lots[j]
        witness.append(dict(demand_id=d.demand_id, supply_id=s.id, item_id=s.item, warehouse_id=s.warehouse,
                            allocated_quantity=value, consume_at=d.consume_at, consume_s=seconds[i], order_id=d.order_id,
                            operation_id=d.operation_id, operation_instance_id=d.operation_instance_id, unit_id=d.unit_id))
    return sorted(witness, key=lambda r: (r["demand_id"], r["supply_id"], r["order_id"], r["operation_instance_id"]))
