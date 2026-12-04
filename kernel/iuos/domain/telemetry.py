"""Project equipment observations onto planning resources independently of MES progress."""

from dataclasses import replace
from datetime import UTC, datetime
from math import isfinite

from .models import OperationalState, ResourceDimension


def _finite_temperature(value):
    try:
        temperature = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return temperature if isfinite(temperature) else None


def exceeds_temperature(value, limit):
    temperature = _finite_temperature(value)
    return value is not None and (temperature is None or temperature > limit)


def _observed_instant(sample):
    try:
        observed = datetime.fromisoformat(sample.observed_at)
        return observed.astimezone(UTC) if observed.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def is_stale_telemetry(sample) -> bool:
    return bool(sample.measurements.get("stale")) or _observed_instant(sample) is None


def measured_values(metrics):
    """Keep source values in optimistic locks. Freshness is evaluated at read time."""
    return {name: value for name, value in metrics.items() if name != "stale"}


def telemetry_rejection(resource, sample, *, as_of=None):
    if sample is None:
        return "missing equipment telemetry" if resource.dimension == ResourceDimension.EQUIPMENT and resource.telemetry_required else None
    if is_stale_telemetry(sample):
        return "stale telemetry"
    if as_of is not None:
        period = sample.poll_stale_seconds
        if period is None:
            period = sample.measurements.get("poll_stale_seconds", resource.metrics.get("poll_stale_seconds", 10))
        if type(period) not in (float, int) or not isfinite(period) or period <= 0:
            return "invalid telemetry expiry interval"
        try:
            age = (datetime.fromisoformat(as_of) - _observed_instant(sample)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return "invalid telemetry cut time"
        if not -120 <= age <= period:
            return "stale telemetry at frozen cut"
    return None


def latest_telemetry(samples) -> dict:
    latest = {}
    ranks = {}
    for sample in samples:
        instant = _observed_instant(sample)
        # An undated reading in this poll cannot be proved older than a healthy one.
        rank = (instant is None, instant, bool(sample.measurements.get("stale")))
        if sample.resource_id not in ranks or rank >= ranks[sample.resource_id]:
            ranks[sample.resource_id] = rank
            latest[sample.resource_id] = sample
    return latest


def observed_resource(resource, sample, limit):
    if sample is None:
        if resource.is_available() and telemetry_rejection(resource, sample):
            return replace(resource, state=OperationalState.DEGRADED)
        return resource
    measured = sample.measurements.get("spindle_temp_c")
    temperature = _finite_temperature(measured)
    stale = is_stale_telemetry(sample)
    tripped = sample.state in (OperationalState.STOPPED, OperationalState.MAINTENANCE, OperationalState.DEGRADED)
    overheated = measured is not None and (temperature is None or temperature > limit)
    metrics = dict(resource.metrics)
    if temperature is not None:
        metrics["spindle_temp_c"] = temperature
    if tripped or overheated:
        next_state = OperationalState.STOPPED
    elif stale:
        next_state = OperationalState.DEGRADED
    elif resource.is_available() and sample.state == OperationalState.RUNNING:
        next_state = OperationalState.RUNNING
    else:
        next_state = resource.state
    return replace(resource, state=next_state, metrics=metrics)
