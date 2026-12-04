"""Reified resource and start-time anchors shared by the scheduling strategies."""


def _negate(value):
    return 1 - value if isinstance(value, int) else ~value


def conjunction(model, name, flags):
    flags = tuple(flags)
    if any(isinstance(v, int) and not v for v in flags):
        return 0
    variables = tuple(v for v in flags if not isinstance(v, int))
    if len(variables) < 2:
        return variables[0] if variables else 1
    result = model.new_bool_var(name)
    model.add_bool_and(variables).only_enforce_if(result)
    model.add_bool_or([~v for v in variables]).only_enforce_if(~result)
    return result


def resource_match(model, key, expected, choices):
    if set(expected) - choices.keys():
        return 0
    return conjunction(model, f"same_resources/{key}",
                       (used if rid in expected else _negate(used) for rid, used in choices.items()))


def freeze_breaks(model, anchors, assignments):
    """A free position in the sequence is permitted only when its penalty is paid."""
    broken = []
    for key, anchor in anchors.items():
        flag = model.new_bool_var(f"freeze_broken/{key[0]}/{key[1]}")
        broken.append(flag)
        if key not in assignments:
            model.add(flag == 1)
            continue
        start, choices = assignments[key]
        same_resources = resource_match(model, key, anchor.resource_ids, choices)
        on_time = model.new_bool_var(f"on_time/{key}")
        model.add(start == anchor.start_s).only_enforce_if(on_time)
        model.add(start != anchor.start_s).only_enforce_if(~on_time)
        model.add(flag + conjunction(model, f"unchanged/{key}", (same_resources, on_time)) == 1)
    return tuple(broken)


def job_assignments(schedule, keys):
    assignments = {}
    for key in keys & schedule.tasks.keys():
        task = schedule.tasks[key]
        resources = dict.fromkeys(task.locked.resource_ids, 1) if task.locked else task.choices
        assignments[key] = task.start, resources
    return assignments


def job_freezes(schedule, anchors):
    return freeze_breaks(schedule.model, anchors, job_assignments(schedule, anchors.keys()))
