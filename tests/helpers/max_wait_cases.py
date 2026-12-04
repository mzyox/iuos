"""Two independent encodings of bounded repair-free transfers for K1.1 triangle tests."""

from dataclasses import dataclass
import z3

from tests.fakes.coverage_cases import checked_graph, cut, stamp
from tests.helpers.exhaustive_oracle import Problem, Station, Task, Transfer


@dataclass(frozen=True)
class Cell:
    count: int = 3
    form: int = 1
    finish: int = 2
    lag: int = 1
    wait: int = 2
    closure: int = 0
    horizon: int = 12
    due: int = 5
    capacity: int = 1

    def job(self, n):
        return f"order-{n}"


def oracle_problem(cell):
    tasks, arcs = [], []
    for n in range(cell.count):
        order = cell.job(n)
        for stage, duration in (("form", cell.form), ("finish", cell.finish)):
            tasks.append(Task(order + stage, order, duration, ("machine-" + stage,)))
        arcs.append(Transfer(order + "form", order + "finish", cell.lag, cell.wait, "queue"))
    outage = ((0, cell.closure),) if cell.closure else ()
    stations = {"machine-form": Station(), "machine-finish": Station(unavailable=outage)}
    deadlines = {cell.job(n): cell.due + n for n in range(cell.count)}
    return Problem(tuple(tasks), tuple(arcs), stations, cell.horizon, {"queue": cell.capacity}, deadlines)


def graph_for(cell, model):
    view = cut(model, cell.count)
    view["plant"]["horizon_s"] = cell.horizon
    first, second = view["processes"]["operations"]
    first.update(duration_s=cell.form, min_lag_s=cell.lag)
    second.update(duration_s=cell.finish)
    second["parameters"]["max_wait_s"] = cell.wait
    orders = []
    for n, unit in enumerate(view["units"]):
        oid, due = cell.job(n), cell.due + n
        unit["order_id"] = oid
        # Use the same identifier for the test's unit- and order-scoped assignments.
        unit["unit_id"] = oid
        orders.append(dict(view["orders"][0], order_id=oid, quantity=1, due_s=due,
                           due_at=stamp(view, due), tardiness_weight=1))
    view["orders"] = orders
    tokens = view["revisions"]
    for prefix in ("order", "schedule", "execution"):
        token = tokens.pop(prefix + ":ORDER-A")
        tokens.update({f"{prefix}:{order['order_id']}": token for order in orders})
    if cell.closure:
        view["resources"][1]["unavailable_windows"] = [[stamp(view, 0), stamp(view, cell.closure)]]
    buf = view["buffers"][0]
    buf.update(capacity=cell.capacity, kind="random_access",
               resequence_policy={"allow_resequence": True, "max_swap_window": cell.count})
    buf["lanes"][0]["capacity"] = cell.capacity
    return checked_graph(view)


def z3_optimum(cell):
    """Direct mathematical formulation independent of both the CP model and enumeration."""
    optimizer = z3.Optimize()
    a = [z3.Int(f"a_{i}") for i in range(cell.count)]
    b = [z3.Int(f"b_{i}") for i in range(cell.count)]
    arrivals = [t + cell.form for t in a]
    for i, (up, down, arrival) in enumerate(zip(a, b, arrivals, strict=True)):
        optimizer.add(up >= 0, down + cell.finish <= cell.horizon, down >= cell.closure)
        optimizer.add(down - arrival >= cell.lag, down - arrival <= cell.wait)
        for j in range(i):
            optimizer.add(z3.Or(arrival <= a[j], arrivals[j] <= up))
            optimizer.add(z3.Or(down + cell.finish <= b[j], b[j] + cell.finish <= down))
    for t in arrivals:
        occupancy = z3.Sum([z3.If(z3.And(entered <= t, t < left), 1, 0)
                            for entered, left in zip(arrivals, b, strict=True)])
        optimizer.add(occupancy <= cell.capacity)
    late = [end + cell.finish - (cell.due + i) for i, end in enumerate(b)]
    tardiness = z3.Sum([z3.If(value > 0, value, 0) for value in late])
    makespan = z3.Int("makespan")
    optimizer.add(*[makespan >= value + cell.finish for value in b])
    optimizer.minimize(tardiness)
    optimizer.minimize(makespan)
    status = optimizer.check()
    if status == z3.unsat:
        return None
    if status != z3.sat:
        raise AssertionError(f"Unexpected Z3 result {status}")
    model = optimizer.model()
    return model.eval(tardiness).as_long(), model.eval(makespan).as_long()
