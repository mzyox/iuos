"""Read FUXA project tags and group device observations into telemetry samples."""

from collections import defaultdict
from datetime import UTC, datetime
import json
from math import isfinite

from iuos.domain import OperationalState, TelemetrySample

from ._values import state, timestamp
from .http_client import AdapterError, HttpClient

_MEASUREMENTS = ("spindle_temp_c", "alarm_code", "power_kw")
_FIELDS = {"state", *_MEASUREMENTS}
_STATE_CODES = {0: OperationalState.IDLE, 1: OperationalState.RUNNING, 2: OperationalState.STOPPED}


class FuxaScadaAdapter(HttpClient):
    def __init__(
        self, base_url, poll_stale_seconds=10.0, *, api_key="", username="", password="", transport=None,
        resource_aliases=None,
    ):
        super().__init__(base_url, {"x-api-key": api_key} if api_key else None, transport)
        self._stale_after = poll_stale_seconds
        self._resource_aliases = dict(resource_aliases or {})
        self._credentials = {"username": username, "password": password} if (username and password) else None

    def _auth_headers(self):
        if self._credentials is None:
            return None
        token = (self.request("POST", "/api/signin", body=self._credentials).get("data") or {}).get("token")
        if not token:
            raise AdapterError("FUXA signin returned no token")
        return {"x-access-token": token}

    def health(self):
        return super().health("/api/settings")

    def read_telemetry(self, resource_ids=None) -> tuple[TelemetrySample, ...]:
        if resource_ids is not None and not resource_ids:
            return ()
        headers = self._auth_headers()
        project = self.request("GET", "/api/project", headers=headers)
        tags, expected = _device_tags(project, resource_ids, self._resource_aliases)
        if not expected:
            return ()
        observations = defaultdict(dict)
        items = list(tags)
        for index in range(0, len(items), 50):
            rows = self.request("GET", "/api/getTagValue",
                                query={"ids": json.dumps(items[index:index + 50])}, headers=headers)
            for row in rows:
                if row["id"] in tags:
                    resource, name, scale = tags[row["id"]]
                    observations[resource][name] = (row, scale)
        now = datetime.now(UTC)
        return tuple(self._sample(resource, observations[resource], expected[resource], now)
                     for resource in sorted(expected))

    def _sample(self, resource, values, required, now):
        times = []
        for name in required:
            entry = values.get(name)
            if entry is None or entry[0].get("value") is None:
                break
            observed = entry[0].get("timestamp") or entry[0].get("ts")
            try:
                times.append(_parse_ts(observed))
            except (TypeError, ValueError, OverflowError, OSError):
                break
        measurements = {}
        complete = len(times) == len(required)
        for name in _MEASUREMENTS:
            entry = values.get(name)
            if entry is not None and entry[0].get("value") is not None:
                raw, scale = entry[0]["value"], entry[1]
                if name == "alarm_code" and isinstance(raw, str):
                    measurements[name] = raw
                    continue
                try:
                    value = float(raw) / scale
                    if isinstance(raw, bool) or not isfinite(value):
                        raise ValueError("non-numeric reading")
                    measurements[name] = round(value, 2) if scale != 1.0 else value
                except (TypeError, ValueError, OverflowError):
                    complete = False
        observed_at = min(times).isoformat() if complete else ""
        if not complete or any(not -120.0 <= (now - seen).total_seconds() <= self._stale_after for seen in times):
            measurements["stale"] = True
        raw_state = None if "state" not in values else values["state"][0].get("value")
        parsed_state = _parse_state(raw_state) if raw_state is not None else state(None)
        return TelemetrySample(resource, observed_at, parsed_state, measurements, self._stale_after)


def _parse_ts(value):
    if isinstance(value, (int, float)) and value > 1e12:
        return datetime.fromtimestamp(value / 1000.0, tz=UTC)
    return timestamp(value)


def _parse_state(value):
    if isinstance(value, int) and not isinstance(value, bool) and value in _STATE_CODES:
        return _STATE_CODES[value]
    return state(value)


def _device_tags(project, resource_ids, aliases):
    selected = None if resource_ids is None else set(resource_ids)
    tags, expected = {}, defaultdict(set)
    sources = defaultdict(set)
    for device in (project.get("devices") or {}).values():
        device_name = device.get("name")
        for tag_id, tag in (device.get("tags") or {}).items():
            key, tag_name = tag.get("id") or tag_id, str(tag.get("name") or "").strip()
            parsed = _classify_tag(device_name, tag_name)
            if parsed is None:
                continue
            native, field_name, scale, required_set = parsed
            resource = aliases.get(native, native)
            if selected is not None and resource not in selected:
                continue
            tags[key] = (resource, field_name, scale)
            sources[resource].add(native)
            expected[resource].update(required_set)
    # If both names are instrumented, their readings cannot be merged safely.
    return {key: info for key, info in tags.items() if len(sources[info[0]]) == 1}, expected


def _classify_tag(device_name, tag_name):
    if tag_name in _FIELDS and device_name:
        return (device_name, tag_name, 1.0, _FIELDS)
    parts = tag_name.split()
    fields = {"state": "state", "temp": "spindle_temp_c", "alarm": "alarm_code", "alarm_code": "alarm_code"}
    if len(parts) == 2 and (field_name := fields.get(parts[1].lower())):
        scale = 10.0 if field_name == "spindle_temp_c" else 1.0
        return (parts[0], field_name, scale, {"state", "spindle_temp_c", field_name})
    return None
