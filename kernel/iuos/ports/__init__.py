"""Protocols for external systems and kernel services."""

from .industrial import AdapterBundle, ControlPort, ExecutionPort, InventoryPort, OrderPort, ProcessPort, SchedulePort, TelemetryPort
from .ring0 import Ring0Port

__all__ = [
    "AdapterBundle", "ControlPort", "ExecutionPort", "InventoryPort", "OrderPort", "ProcessPort",
    "Ring0Port", "SchedulePort", "TelemetryPort",
]
