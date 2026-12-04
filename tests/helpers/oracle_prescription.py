"""Independent exhaustive oracle for two unary visits and one incoming lot."""

from itertools import product


def top(wire, policy, k):
    order, = wire["orders"]
    supply, = wire["materials"]["supplies"]
    first, last = wire["processes"]["operations"]
    rules = policy["rules"]
    choices = [[0, *range(r["min_delta_s"], r["max_delta_s"] + 1, r["step_s"])] for r in rules]
    legal = []
    for vector in product(*choices):
        if not any(vector):
            continue
        due, arrival, horizon = order["due_s"], supply["available_s"], wire["plant"]["horizon_s"]
        actions, cost = [], 0
        for rule, delta in zip(rules, vector, strict=True):
            if delta:
                actions.append((rule["kind"], rule["object_id"], delta))
                cost += delta * rule["weight"]
            if rule["kind"] == "commercial_due":
                due += delta
            if rule["kind"] == "authorized_overtime":
                horizon += delta
            if rule["kind"] == "negotiable_arrival":
                arrival -= delta
        # There is one piece, two distinct unary machines and zero transport.
        # Every legal first start and successor start is in this finite rectangle.
        end = min(horizon, due) - last["duration_s"]
        if any(start + first["duration_s"] <= follow and arrival <= follow
               for start in range(end + 1) for follow in range(end + 1)):
            legal.append((len(actions), cost, tuple(sorted(actions))))
    return sorted(legal)[:k]
