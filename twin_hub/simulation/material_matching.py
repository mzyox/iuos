"""Exact integral bipartite matching for simultaneous issues on a simulation track."""

from collections import defaultdict, deque


def _connect(graph, source, target, capacity):
    graph[source][target] = capacity
    graph[target][source] = 0


def _augment(graph):
    """Reassign flexible issues along alternating paths to preserve restricted sources."""
    parents = {"needs": None}
    queue = deque(parents)
    while queue and "stock" not in parents:
        source = queue.popleft()
        for target, room in graph[source].items():
            if room > 0 and target not in parents:
                parents[target] = source
                queue.append(target)
    if "stock" not in parents:
        return False
    edges = []
    target = "stock"
    while (source := parents[target]) is not None:
        edges.append((source, target))
        target = source
    amount = min(graph[s][t] for s, t in edges)
    for s, t in edges:
        graph[s][t] -= amount
        graph[t][s] += amount
    return True


def _allocate(requests, balances):
    graph = defaultdict(dict)
    for idx, (row, quantity, choices) in enumerate(requests):
        _connect(graph, "needs", idx, quantity)
        for supply_id in choices:
            lot = ("lot", supply_id)
            _connect(graph, idx, lot, quantity)
            if lot not in graph["stock"]:
                _connect(graph, lot, "stock", balances[supply_id])
    while _augment(graph):
        pass
    remaining = [(requests[i][0], missing) for i, missing in graph["needs"].items() if missing]
    issued = [(requests[i][0], sid, graph["lot", sid].get(i, 0))
              for i, (_, _, choices) in enumerate(requests) for sid in choices if graph["lot", sid].get(i, 0)]
    return remaining, issued


def _shortages(missing, unit=None):
    shortages = {}
    for row, deficit in missing:
        identity = unit if unit is not None else row
        key = identity["unit_id"], row["demand_id"]
        info = shortages.setdefault(key, dict(
            demand_id=row["demand_id"], item_id=row["item_id"], operation_id=row["operation_id"],
            unit_id=identity["unit_id"], order_id=identity["order_id"], stock_uom=row["stock_uom"],
            allowed_warehouse_ids=list(row["allowed_warehouse_ids"]), shortage_quantity=0))
        info["shortage_quantity"] += deficit
    return list(shortages.values())
