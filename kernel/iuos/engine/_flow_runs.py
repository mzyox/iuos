"""Audit ordered resource run lengths after the immutable execution prefix."""

from itertools import groupby

from iuos.domain.flow_instances import flow_key


def check_runs(keys, name, rows, units, stage, scenario, locks, violations):
    events = scenario["lines"][name].get("isolated_setup_history", ())
    if events:
        historic = {uid for _, _, uid, _, _ in events}
        keys = [setting for _, _, _, setting, _ in events] + [
            units[r["unit"]]["attributes"][stage] for r in rows if r["unit"] in units and r["unit"] not in historic
            and stage in units[r["unit"]]["route"]]
    runs = [{"key": key, "count": sum(1 for _ in run)} for key, run in groupby(keys)]
    bounds = scenario["run_length_bounds"].get(name)
    if bounds:
        frozen = len(events) if events else sum(flow_key(units[row["unit"]], stage, row.get("operation_instance_id")) in locks
                                                for row in rows if row.get("unit") in units)
        cursor = 0
        for run in runs:
            cursor += run["count"]
            if cursor <= frozen:
                continue
            short = run["count"] < bounds["minimum"]
            long = run["count"] > bounds["maximum"]
            if short or long:
                violations.append(f"{name} run {run['key']} of {run['count']} is outside its bounds")
    return runs
