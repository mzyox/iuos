"""Shared time and protocol errors for the read-only twin."""

from datetime import UTC, datetime
import re


class HubError(ValueError):
    def __init__(self, status, code, message, field_path="$"):
        super().__init__(message)
        self.status, self.code, self.path = status, code, field_path


def second(value):
    if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})", value):
        raise HubError(422, "SCHEMA_INVALID", "需要带时区偏移的 ISO-8601 整秒")
    try:
        return int(datetime.fromisoformat(value).timestamp())
    except ValueError as exc:
        raise HubError(422, "SCHEMA_INVALID", "无效时间") from exc


def timestamp(sec):
    return datetime.fromtimestamp(sec, UTC).isoformat(timespec="seconds")


def event_key(body):
    return (second(body["occurred_at"]), body["stream_id"], body["sequence_no"], body["event_id"])
