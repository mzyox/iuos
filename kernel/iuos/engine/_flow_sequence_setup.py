"""Model per-line changeover intervals and consecutive run bounds."""


def _changeover_slots(model, table, label, initial_setup, stages, slot_starts, slot_ends, frozen, occupied):
    codes = {name: ix for ix, name in enumerate(table)}
    entries = [(codes[a], codes[b], change["seconds"], change["cost"])
               for a, row in table.items() for b, change in row.items()]
    time_max = max(row[2] for row in entries)
    cost_max = max(row[3] for row in entries)
    previous = codes[initial_setup]
    previous_end = 0
    costs = []
    for k, current in enumerate(stages):
        switch_s = model.new_int_var(0, time_max, f"{label}:{k}:switch_s")
        switch_cost = model.new_int_var(0, cost_max, f"{label}:{k}:switch_cost")
        model.add_allowed_assignments([previous, current, switch_s, switch_cost], entries)
        model.add(slot_starts[k] >= previous_end + (0 if k < frozen else switch_s)).only_enforce_if(occupied)
        previous, previous_end = current, slot_ends[k]
        costs.append(switch_cost)
    return costs


def _bounded_runs(model, contents, kind_count, bounds, prefix):
    if len(prefix) == len(contents):
        return
    minimum, maximum = bounds["minimum"], bounds["maximum"]
    index = lambda kind, length: kind * maximum + length
    transitions = [(0, kind, index(kind, 1)) for kind in range(kind_count)]
    accepting = []
    for kind in range(kind_count):
        for length in range(1, maximum + 1):
            state = index(kind, length)
            if length < maximum:
                transitions.append((state, kind, index(kind, length + 1)))
            if length >= minimum:
                accepting.append(state)
                transitions.extend((state, other, index(other, 1))
                                   for other in range(kind_count) if kind != other)
    initial = 0
    if prefix:
        length = 1
        while length < len(prefix) and prefix[-length - 1] == prefix[-1]:
            length += 1
        # The first new unit may end an emergency batch. Extending it carries the actual count.
        initial = kind_count * maximum + 1
        transitions.extend((initial, key, index(key, 1)) for key in range(kind_count) if key != prefix[-1])
        if length < maximum:
            transitions.append((initial, prefix[-1], index(prefix[-1], length + 1)))
    model.add_automaton(contents[len(prefix):], initial, accepting, transitions)
