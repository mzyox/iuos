"""Receiver orchestration and the bounded live inspector."""

from collections import deque
from contextlib import contextmanager
from threading import Condition, Lock
from time import monotonic
from .errors import error
from .journal import Journal
from .resume import resume
from .validation import ValidationError, validate
from .wire import base_url


ROUTES = {"register": "register", "ingest/telemetry": "telemetry",
          "ingest/station-events": "station_event", "ingest/domain-events": "domain_event"}


class ReceiverState:
    def __init__(self, db_path, *, strict_unknown_fields=False):
        self.db_path = db_path
        self.strict_unknown_fields = strict_unknown_fields
        self.journal = Journal(db_path)
        self.changed = Condition()
        self.run_lock = Lock()
        self.packets = deque(maxlen=192)
        self.registrations = self.journal.registrations()
        self.cursor = 0
        self.adapter_url = next((r["callback_base_url"].rstrip("/") for r in self.registrations.values()), "")
        self.report = None
        self.stopping = False
        self.capture = None

    def emit(self, kind, **fields):
        with self.changed:
            self.cursor += 1
            self.packets.append({"seq": self.cursor, "type": kind, **fields})
            self.changed.notify_all()

    def since(self, seq, timeout=0):
        with self.changed:
            self.changed.wait_for(lambda: self.cursor > seq or self.stopping, timeout)
            return [row for row in self.packets if row["seq"] > seq]

    def select(self, value):
        with self.changed:
            value = base_url(value)
            if self.adapter_url != value:
                self.adapter_url = value
                self.report = None
            self.emit("connection", **self.overview())

    def overview(self):
        with self.changed:
            return {"adapter_url": self.adapter_url, "registrations": list(self.registrations.values()),
                    "strict_unknown_fields": self.strict_unknown_fields, "report": self.report, **self.journal.overview()}

    def resume(self, plant_namespace, source_id, stream_id, *, probe=False):
        return resume(self, plant_namespace, source_id, stream_id, probe=probe)

    def ingest(self, route, body):
        with self.changed:
            try:
                strict = self._strict_for(route, body)
                validate(ROUTES[route], body, strict_unknown_fields=strict)
                status, result = self._accept(route, body)
            except ValidationError as exc:
                status, result = 422, error("SCHEMA_INVALID", exc.message, exc.path)
            except (OverflowError, ValueError) as exc:
                status, result = 422, error("SCHEMA_INVALID", str(exc))
            self.emit("packet", route=route, status=status, body=body, result=result)
            if status == 200 and route != "register" and not result.get("replayed"):
                self.emit("stream", plant_namespace=body["plant_namespace"], stream_id=body["stream_id"],
                          source_id=body["source_id"], acked_sequence_no=result["acked_sequence_no"],
                          sequence_gap=result.get("sequence_gap"))
            if status == 200 and self.capture and route in ("ingest/telemetry", "ingest/station-events"):
                adapter, rows, _ = self.capture
                plant = body["plant_namespace"]
                if self.registrations[plant]["callback_base_url"].rstrip("/") == adapter:
                    rows.setdefault((plant, route), []).append((body, result))
            return status, result

    def _strict_for(self, route, body):
        if self.capture and isinstance(body, dict) and isinstance(body.get("plant_namespace"), str):
            adapter, _, override = self.capture
            registration = body if route == "register" else self.registrations.get(body["plant_namespace"], {})
            url = registration.get("callback_base_url")
            if override is not None and isinstance(url, str) and url.rstrip("/") == adapter:
                return override
        return self.strict_unknown_fields

    def _accept(self, route, body):
        plant = body["plant_namespace"]
        if route == "register":
            address = base_url(body["callback_base_url"])
            self.journal.register(body)
            self.registrations[plant] = body
            if not self.adapter_url:
                self.adapter_url = address
            self.emit("connection", **self.overview())
            return 200, {"registered": True, "plant_namespace": plant}
        if plant not in self.registrations:
            return 422, error("SCHEMA_INVALID", "请先注册该厂区", "$.plant_namespace")
        return self.journal.append(route, body)

    @contextmanager
    def capture_pushes(self, adapter, *, strict_unknown_fields=None):
        with self.changed:
            self.capture = adapter, {}, strict_unknown_fields
        try:
            yield
        finally:
            with self.changed:
                self.capture = None

    def pushed(self, plant, adapter, timeout):
        deadline = monotonic() + timeout
        with self.changed:
            _, capture, _ = self.capture
            while True:
                registration = self.registrations.get(plant, {})
                telemetry = capture.get((plant, "ingest/telemetry"))
                stations = capture.get((plant, "ingest/station-events"))
                if registration.get("callback_base_url", "").rstrip("/") == adapter and telemetry and stations:
                    return registration, list(telemetry), list(stations)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise ValueError("未收到目标适配器同厂区的注册、实时遥测及 MES 确认过站报文")
                self.changed.wait(remaining)
