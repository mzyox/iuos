"""Translate frePPLe resource skills, availability and capacity."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
import json
from math import floor
import re

from iuos.domain import OperationalState, Resource6RNode, ResourceDimension
from iuos.domain.plant_time import plant_zone

from ._values import split_names, state, timestamp

_CAP_TOKEN = re.compile(r"^[A-Za-z0-9_.\-]+$")


def _pair(aps, first, second):
    # Each endpoint paginates sequentially. Overlap only independent reads
    # within the caller's resource configuration lock.
    with ThreadPoolExecutor(max_workers=1) as pool:
        other = pool.submit(lambda: list(aps.rows(second)))
        return list(aps.rows(first)), other.result()


def resources(aps, resource_ids):
    all_rows, skill_rows = _pair(aps, "resource", "resourceskill")
    owners = {row["owner"] for row in all_rows if row.get("owner")}
    wanted = None if resource_ids is None else set(resource_ids)
    skills = defaultdict(set)
    for row in skill_rows:
        skills[row["resource"]].add(row["skill"])
    if aps._order_prefix and aps._resource_aliases:
        selected = {name for name, canonical in aps._resource_aliases.items() if wanted is None or canonical in wanted}
    else:
        selected = {row["name"] for row in all_rows if row["name"] not in aps._resource_aliases
                    and (wanted is None or row["name"] in wanted)}
    rows = [
        row for row in all_rows
        if row["name"] in selected
        and not (
            row["name"] in owners and not row.get("role") and not row.get("category")
            and not row.get("description") and not skills[row["name"]]
        )
    ]
    if not rows:
        return ()
    calendars = {name for row in rows for key in ("available", "maximum_calendar")
                 if (name := row.get(key))}
    defaults, buckets = {}, defaultdict(list)
    if calendars:
        calendar_rows, bucket_rows = _pair(aps, "calendar", "calendarbucket")
        for row in calendar_rows:
            defaults[row["name"]] = row["defaultvalue"]
        for bucket in bucket_rows:
            buckets[bucket["calendar"]].append(bucket)
    now = datetime.now(UTC).astimezone(plant_zone(aps._plant_timezone))
    result = tuple(_resource(row, skills[row["name"]], defaults, buckets, now) for row in rows)
    return tuple(replace(node, resource_id=aps._resource_aliases.get(node.resource_id, node.resource_id))
                 for node in result)


def _description_meta(raw):
    if not isinstance(raw, str) or not raw.strip():
        return set(), {}
    text = raw.strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            return set(), {}
        if not isinstance(data, dict):
            return set(), {}
        caps = set(split_names(data.get("capabilities")))
        metrics = {k: float(data[k]) for k in ("power_kw", "cycle_time_min") if isinstance(data.get(k), (int, float))}
        return caps, metrics
    tokens = [part.strip() for part in text.split(",") if part.strip()]
    if tokens and all(_CAP_TOKEN.match(token) for token in tokens):
        return set(tokens), {}
    return set(), {}


def _resource(row, skills, defaults, buckets, now):
    available = row.get("available")
    maximum = row.get("maximum_calendar")
    capacity = _calendar(maximum, defaults, buckets, now) if maximum else float(row.get("maximum", 1) or 0)
    operating = state(row.get("state") or OperationalState.IDLE)
    if available and _calendar(available, defaults, buckets, now) <= 0:
        operating = OperationalState.STOPPED
    desc_caps, desc_metrics = _description_meta(row.get("description"))
    metrics = {name: float(row.get(name) or desc_metrics.get(name, 0)) for name in ("power_kw", "cycle_time_min")}
    groups = (row["owner"],) if row.get("owner") else ()
    unavailable = _unavailable_windows(available, maximum, defaults, buckets, now) if (available or maximum) else ()
    return Resource6RNode(
        row["name"], ResourceDimension.EQUIPMENT, row.get("role") or row.get("category") or "equipment",
        skills.union(split_names(row.get("capabilities")), desc_caps), operating, max(0, floor(capacity)),
        metrics, groups=groups, unavailable_windows=unavailable,
    )


def _unavailable_windows(available, maximum, defaults, buckets, now):
    tz = now.tzinfo or UTC
    day0 = now.date() - timedelta(days=1)
    days = [day0 + timedelta(days=offset) for offset in range(9)]
    horizon_start = datetime.combine(days[0], time(0, 0), tz).astimezone(UTC)
    horizon_end = datetime.combine(days[-1] + timedelta(days=1), time(0, 0), tz).astimezone(UTC)
    points = {horizon_start, horizon_end}
    relevant = [bucket for cal in (available, maximum) if cal for bucket in buckets[cal]]
    for day in days:
        day_start = datetime.combine(day, time(0, 0), tz).astimezone(UTC)
        day_end = datetime.combine(day + timedelta(days=1), time(0, 0), tz).astimezone(UTC)
        points.add(day_start)
        points.add(day_end)
        weekday = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")[day.weekday()]
        for bucket in relevant:
            if not bucket.get(weekday, True):
                continue
            start_t = time.fromisoformat(bucket.get("starttime") or "00:00")
            points.add(datetime.combine(day, start_t, tz).astimezone(UTC))
            end_raw = bucket.get("endtime")
            if end_raw:
                end_t = time.fromisoformat(end_raw)
                points.add(day_end if end_t >= time(23, 59, 59) else datetime.combine(day, end_t, tz).astimezone(UTC))
    for bucket in relevant:
        for key in ("startdate", "enddate"):
            if bucket.get(key):
                instant = timestamp(bucket[key]).astimezone(UTC)
                if horizon_start <= instant <= horizon_end:
                    points.add(instant)
    ordered = sorted(points)
    merged = []
    for left, right in zip(ordered, ordered[1:]):
        if left >= right:
            continue
        mid = (left + (right - left) / 2).astimezone(tz)
        off = ((available and _calendar(available, defaults, buckets, mid) <= 0)
               or (maximum and _calendar(maximum, defaults, buckets, mid) < 1))
        if not off:
            continue
        if merged and merged[-1][1] == left:
            merged[-1] = (merged[-1][0], right)
        else:
            merged.append((left, right))
    return tuple((start.isoformat(), end.isoformat()) for start, end in merged)


def _calendar(name, defaults, buckets, now):
    active = [b for b in buckets[name] if _active(b, now)]
    value = min(active, key=lambda b: b["priority"])["value"] if active else defaults.get(name)
    return float(value or 0)


def _active(bucket, now):
    day = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")[now.weekday()]
    clock = now.time()
    begins = bucket.get("startdate")
    ends = bucket.get("enddate")
    return ((not begins or timestamp(begins) <= now) and (not ends or now < timestamp(ends))
            and bucket.get(day, True) and time.fromisoformat(bucket.get("starttime") or "00:00") <= clock
            and clock <= time.fromisoformat(bucket.get("endtime") or "23:59:59.999999"))
