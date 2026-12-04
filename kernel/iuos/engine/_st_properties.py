"""Properties are derived from the signed I/O policy, independently of the source translator."""

from itertools import combinations

from ._st_scan import initial, scan
from .st_machine import COMMANDS, FLAGS, TIMERS, WORDS


class Concrete:
    And = staticmethod(lambda *args: all(args))
    Or = staticmethod(lambda *args: any(args))
    Not = staticmethod(lambda value: not value)
    If = staticmethod(lambda flag, yes, no: yes if flag else no)


def _timer(ops, name, spec, prior, result, enabled):
    pt = ((spec[name.lower()+"_ms"] + spec["scan_ms"] - 1)//spec["scan_ms"])*spec["scan_ms"]
    plus = prior[name+"ET"] + spec["scan_ms"]
    elapsed = ops.If(ops.And(enabled, prior[name+"Prev"]), ops.If(plus < pt, plus, pt), 0)
    done = ops.And(enabled, elapsed >= pt)
    bad = ops.Or(result[name+"ET"] != elapsed, result[name+"Q"] != done, result[name+"In"] != enabled,
                 result[name+"Prev"] != enabled, result[name+"PT"] != pt)
    return done, bad


def violations(ops, spec, standby, prior, inputs, result):
    logical = {n: inputs[n] if spec["inputs"][n]["polarity"] == "active_high" else ops.Not(inputs[n])
               for n in FLAGS}
    hot = inputs["TempDeciC"] >= spec["max_temp_deci_c"]
    stale = inputs["AgeMs"] >= spec["stale_ms"]
    lost = ops.Not(logical["Connected"])
    stopped = ops.Or(standby, logical["Standby"])
    trip = ops.Or(logical["Reset"], *(ops.Not(logical[n]) for n in ("MachineReady", "InterlockOk", "StopOk")))
    allowed = ops.Not(ops.Or(trip, stopped, hot, stale, lost))
    active = ops.Or(*(result[n] for n in COMMANDS))
    overlap = ops.Or(*(ops.And(result[x], result[y]) for x, y in combinations(COMMANDS, 2)))
    phase = prior["Phase"]
    edge = ops.And(logical["Request"], ops.Not(prior["Previous"]))
    expected = ops.If(ops.And(phase == 0, edge), 1, phase)
    timer_errors = []
    for index, timer in enumerate(TIMERS, 1):
        done, bad = _timer(ops, timer, spec, prior, result, ops.And(phase == index, allowed))
        timer_errors.append(bad)
        expected = ops.If(done, (index+1) % 4, expected)
    expected = ops.If(allowed, expected, 0)
    mismatch = ops.Or(*(result[n] != (result["Phase"] == i) for i, n in enumerate(COMMANDS, 1)))
    return dict(mutual_exclusion=overlap, overtemperature=ops.And(active, hot), offline=ops.And(active, lost),
                stale=ops.And(active, stale), standby_stop=ops.And(stopped, active), reset_interlocks=ops.And(trip, active),
                ton_boundary=ops.Or(*timer_errors), output_mapping=mismatch,
                transition=ops.Or(result["Phase"] != expected, result["Previous"] != logical["Request"],
                                  result["Allowed"] != allowed, result["Demand"] != logical["Request"]))


def _inputs(row):
    if (not isinstance(row, dict) or set(row) != {*FLAGS, *WORDS} or any(type(row[k]) is not bool for k in FLAGS)
            or any(type(row[k]) is not int for k in WORDS) or not -32768 <= row["TempDeciC"] <= 32767
            or not 0 <= row["AgeMs"] <= 65535):
        raise ValueError("Scan input has an unsupported type or range")
    return row


def concrete(program, spec, standby, inputs):
    trace, prior = [], initial()
    for sample in inputs:
        state = scan(program, prior, _inputs(sample), Concrete)
        bad = violations(Concrete, spec, standby, prior, sample, state)
        timers = {n: {k: state[n+k] for k in ("In", "PT", "ET", "Q")} for n in TIMERS}
        trace.append(dict(inputs=sample, phase=state["Phase"], outputs={k: state[k] for k in COMMANDS},
                          timers=timers, violations=[name for name, bit in bad.items() if bit]))
        prior = state
    return trace
