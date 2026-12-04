"""Whole-second resource and shift availability on the frozen observation clock."""

from datetime import datetime
from math import inf, isfinite


def second(value, origin):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None or stamp.microsecond:
        raise ValueError("Simulation timestamps require whole seconds and UTC offsets")
    return int((stamp - origin).total_seconds())


def _window(row, origin, numeric_origin):
    if isinstance(row, dict):
        start = row.get("starts_at", row.get("start_at", row.get("start_s")))
        end = row.get("ends_at", row.get("end_at", row.get("end_s")))
    else:
        start, end = row
    edges = [numeric_origin + v if type(v) is int else second(v, origin) for v in (start, end)]
    if edges[1] <= edges[0]:
        raise ValueError("Availability windows must have a positive duration")
    return tuple(edges)


def _off_shift(windows, origin, shift):
    cursor = -inf
    for start, end in sorted(_window(w, origin, shift) for w in windows):
        if start > cursor:
            yield cursor, start
        cursor = max(cursor, end)
    yield cursor, inf


def _unsafe(row, plant, observation, origin):
    data = {**row.get("metrics", {}), **observation.get("metrics", {})}
    limit = row.get("max_spindle_temp_c", data.get("max_spindle_temp_c", plant.get("max_spindle_temp_c", 78.0)))
    temperature = data.get("spindle_temp_c")
    if any(source.get("telemetry_stale") or source.get("stale") for source in
           (row, row.get("metrics", {}), observation, observation.get("metrics", {}))):
        return True
    if row.get("telemetry_required") and not observation and row.get("dimension", "equipment") == "equipment":
        return True
    if observation:
        expiry = observation.get("poll_stale_seconds", data.get("poll_stale_seconds", plant.get("poll_stale_seconds", 10)))
        if type(expiry) not in (int, float) or not isfinite(expiry) or expiry <= 0:
            raise ValueError("Telemetry expiry must be a positive finite number of seconds")
        if -second(observation["observed_at"], origin) > expiry:
            return True
    return (row.get("state", "idle") not in ("idle", "running") or
            observation.get("state", "idle") not in ("idle", "running") or
            data.get("over_temperature") or data.get("overtemperature") or
            limit is not None and temperature is not None and
            (not isfinite(float(temperature)) or float(temperature) > float(limit)))


def _merged(windows):
    result = []
    for left, right in sorted(windows):
        if result and left <= result[-1][1]:
            result[-1] = result[-1][0], max(right, result[-1][1])
        else:
            result.append((left, right))
    return result


class Calendar:
    def __init__(self, snapshot, assumptions):
        self.origin = datetime.fromisoformat(snapshot["as_of"])
        plant = snapshot["plant"]
        self.shift = second(plant["shift_start"], self.origin)
        shift_length = assumptions.get("horizon_s", plant["horizon_s"])
        if type(shift_length) is not int or shift_length < 0:
            raise ValueError("horizon_s must be a nonnegative integer")
        self.shift_end = self.shift + shift_length
        self.horizon = max(0, self.shift_end)
        observations = {}
        for row in sorted(snapshot.get("telemetry", []), key=lambda r: second(r["observed_at"], self.origin)):
            if (second(row["observed_at"], self.origin) <= 0 and
                    row.get("evidence_kind", "confirmed") == "confirmed"):
                observations[row["resource_id"]] = row
        self.windows = {}
        base = [(0, self.shift)] if self.shift > 0 else []
        if plant.get("shift_calendar") is not None:
            base.extend(_off_shift(plant["shift_calendar"], self.origin, self.shift))
        for row in snapshot["resources"]:
            rid = row["resource_id"]
            windows = list(base)
            if _unsafe(row, plant, observations.get(rid, {}), self.origin) or row.get("capacity", 1) == 0:
                windows.append((0, inf))
            windows.extend(_window(w, self.origin, self.shift) for w in row.get("unavailable_windows", []))
            self.windows[rid] = windows
        for spec in [*snapshot.get("unavailable_windows", []), *assumptions.get("ad_hoc_unavailable_windows", [])]:
            rid = spec["resource_id"]
            if rid not in self.windows:
                raise ValueError("Unknown resource in unavailable window")
            self.windows[rid].append(_window(spec, self.origin, 0))
        self.windows = {rid: _merged(windows) for rid, windows in self.windows.items()}
        self.edges = sorted({t for windows in self.windows.values() for w in windows for t in w if 0 < t < inf})

    def down(self, rid, now):
        return any(start <= now < end for start, end in self.windows[rid])

    def elapsed_work(self, group, start, end):
        unavailable = _merged((max(start, a), min(end, b)) for rid in group for a, b in self.windows[rid]
                              if a < end and b > start)
        return end - start - sum(b - a for a, b in unavailable)
