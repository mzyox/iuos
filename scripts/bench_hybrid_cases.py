"""Separate long-route and high-contention hybrid fixtures, counted in physical visits."""

from copy import deepcopy
from math import ceil
from random import Random

from tests.fakes.batch_fixture import membership, report
from tests.fakes.coverage_cases import stamp
from tests.fakes.hybrid_fixture import hybrid_cut


TIERS = (100, 300, 1000)
SHAPES = ("long", "wide")
MODES = ("exact", "decomposed")
SEEDS = tuple(range(101, 131))
PILOT = (90, 91, 92)


def _extend(wire, depth, slots, rng):
    topology = wire["topology"]
    route = topology["segments"][1]["operation_instance_ids"]
    operations = wire["processes"]["operations"]
    for i in range(2, depth):
        stage, machine = f"stage-{i}", f"equipment-{i}"
        operations.append(dict(deepcopy(operations[1]), operation_id=stage, duration_s=rng.randint(3, 5),
                               predecessor_ids=[operations[-1]["operation_id"]], required_roles=[stage]))
        resource = dict(deepcopy(wire["resources"][-1]), resource_id=machine, role=stage)
        resource["layout"].update(upstream_ids=[], downstream_ids=[], stage_order=i, zone=stage)
        wire["resources"].append(resource)
        for j in range(slots):
            topology["slots"].append(dict(resource_id=machine, slot_id=f"{machine}-{j}", initial_setup="type"))
        for unit in wire["units"]:
            unit["route"].append(stage)
            unit["attributes"][stage] = "type"
            key = f"{stage}/{unit['unit_id']}"
            unit["operation_instances"].append(dict(unit["operation_instances"][-1], operation_id=stage,
                                                    operation_instance_id=key))
            route.append(key)


def hybrid_case(visits, shape, seed):
    """One batch member and every suffix visit count once, phase and transfer records count zero."""
    if visits not in TIERS or shape not in SHAPES:
        raise ValueError("Unknown hybrid case")
    rng = Random(seed)
    long = shape == "long"
    width = 10 if long else visits // 2
    depth = visits // width
    load = 5 if long or seed % 2 else 10
    slots = 2 + seed % (2 if long else 3)
    duration = rng.randint(4, 6)
    spacing = max(16, ceil(load / slots)*duration+6)
    groups, lag = width // load, (seed // 3) % 3
    cap = load + (seed // 5) % 3
    families = min(groups, 1 + (seed // 2) % 3)
    horizon = 50 + groups*spacing + 8*depth
    wire = hybrid_cut(groups, load, horizon, capacity=cap, slots=slots, available=20, interval=spacing)
    wire["snapshot_id"] = f"hybrid-{shape}-{visits}-{seed}"
    wire["processes"]["operations"][1]["duration_s"] = duration
    wire["buffers"][0]["min_lag_s"] = lag
    for i, batch in enumerate(wire["topology"]["batches"]):
        batch["recipe_family"] = f"recipe-{i % families}"
        batch["cycle"]["membership_sha256"] = membership(batch)
        for unit in wire["units"][i*load:(i+1)*load]:
            unit["attributes"]["form"] = batch["recipe_family"]
    _extend(wire, depth, slots, rng)
    state, now = (("formed", 0), ("running", 6), ("completed", 15))[seed % 3]
    report(wire, state)
    wire["as_of"] = wire["captured_at"] = stamp(wire, now)
    actual = sum(len(u["operation_instances"]) for u in wire["units"])
    if actual != visits:
        raise ValueError("Hybrid visit count drift")
    factors = dict(width=width, depth=depth, slots_per_stage=slots, recipe_families=families, batches=groups,
                   batch_load=load, buffer_capacity=cap, buffer_min_lag_s=lag, first_batch_state=state,
                   locked_visits=load if now else 0, arrival_spacing_s=spacing, entry_cycle_s=duration)
    return wire, factors
