"""Translate timestamps, state names, and tag lists at native service boundaries."""

from datetime import UTC, datetime
import json
from typing import Mapping

from iuos.domain import OperationalState


def timestamp(value):
    if isinstance(value, (int, float)):
        seconds = value / 1000 if abs(value) >= 100_000_000_000 else value
        return datetime.fromtimestamp(seconds, UTC)
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def split_names(value):
    if isinstance(value, str):
        value = value.split(",")
    return tuple(name.strip() for name in value or () if name.strip())


def parameters(value):
    return dict(json.loads(value) if isinstance(value, str) and value else value or {})


def state(value, default=OperationalState.STOPPED):
    try:
        return OperationalState(str(value).lower())
    except ValueError:
        return default


def plain_json(value):
    if isinstance(value, Mapping):
        return {key: plain_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain_json(item) for item in value]
    return value
