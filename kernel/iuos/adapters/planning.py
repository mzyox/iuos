"""Resolve native connection profiles at the adapter boundary."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Callable

from iuos.domain import AdapterHealth, SemanticGraph
from iuos.ports import AdapterBundle

from .shift_erp import PROTOCOL
from .shift_snapshot import shift_health, read_shift_snapshot
from .shift_dispatch import build_shift_adapters
from .shift_graph import shift_graph


def validate_execution_source(model, raw, adapters=None):
    from .erpnext_dispatch import ERPNextDispatchAdapter
    from .erpnext_mes import ERPNextMesAdapter

    flow = PROTOCOL["model_aliases"].get(model, model) == "flow_sequence"
    expected = "dispatch" if flow else "job_card"
    for section in ("runtime", "erpnext"):
        options = raw.get(section, {})
        if "execution_sources" in options or options.get("execution_source", expected) != expected:
            raise ValueError(f"{model} requires a single execution_source={expected}")
    # Only profiles predating explicit execution sources can use the legacy
    # unscoped adapter bundle. Managed Job Cards require the plant boundary.
    if "inventory" not in raw and any(raw.get(section, {}).get("execution_source") == "job_card"
                                      for section in ("runtime", "erpnext")):
        raise ValueError("Explicit job_card execution requires [inventory] with source_warehouses and wip_warehouse")
    if flow and "inventory" in raw:
        raise ValueError("Native inventory requires job_card execution")
    if adapters and isinstance(adapters.execution, ERPNextMesAdapter if flow else ERPNextDispatchAdapter):
        raise ValueError(f"Incompatible execution port for {model}")


def planning_model(settings, raw=None):
    default = PROTOCOL["native_model"] if settings.get(PROTOCOL["scenario_option"]) else "discrete_job_shop"
    model = settings.get("planning_model", default)
    south = (raw or {}).get("southbound", {})
    if model == "hybrid_plant" and south.get("adapter_url") and south.get("protocol_version") == "1.1":
        return model
    if PROTOCOL["model_aliases"].get(model, model) not in ("flow_sequence", "discrete_job_shop"):
        raise ValueError(f"Unsupported runtime.planning_model: {model}")
    if "adapter_url" not in (raw or {}).get("southbound", {}):
        validate_execution_source(model, raw or {"runtime": settings})
    return model


@dataclass
class PortSource:
    adapters: AdapterBundle
    sync_graph: Callable[..., SemanticGraph]

    def health(self):
        checks = {}
        for name in ("order", "process", "schedule", "execution", "inventory", "telemetry", "control"):
            if (port := getattr(self.adapters, name)) is not None:
                try:
                    checks[name] = port.health()
                except Exception:
                    checks[name] = AdapterHealth(False, "Health check failed")
        return checks


def planning_source(model, raw, credentials, plant, adapters, *, default):
    validate_execution_source(model, raw, adapters)
    if PROTOCOL["model_aliases"].get(model, model) == "flow_sequence":
        ports = adapters or build_shift_adapters(raw, credentials, plant)
        telemetry = ports.telemetry if "fuxa" in raw else None
        return ShiftSource(raw, credentials, plant, replace(ports, process=None, telemetry=telemetry, control=None))
    return default()


class ShiftSource:
    """Load coupled inputs at full graph scope, then project only for display."""

    def __init__(self, raw, credentials, plant, adapters):
        self._raw, self._credentials, self._plant = raw, credentials, plant
        self.aps_reader = None
        self.adapters = adapters

    def read(self):
        kwargs = {"reader": self.aps_reader} if self.aps_reader else {}
        return read_shift_snapshot(self._raw, self._credentials, self._plant, **kwargs)

    def health(self):
        sources = shift_health(self._raw, self._credentials, self._plant)
        if self.adapters.telemetry is not None:
            sources["telemetry"] = self.adapters.telemetry.health()
        return {**sources, "execution": self.adapters.execution.health()}

    def sync_graph(self, order_ids=None, resource_ids=None):
        bookings = None
        if fetch := getattr(self.adapters.schedule, "fetch_bookings", None):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(fetch)
                scene = self.read()
                bookings = pending.result()
        else:
            scene = self.read()
        if resource_ids and set(resource_ids) - scene["lines"].keys():
            raise ValueError("班次中有未知产线。")
        if order_ids and set(order_ids) - {order["id"] for order in scene["orders"]}:
            raise ValueError("班次中有未知订单。")
        telemetry = self.adapters.telemetry
        samples = telemetry.read_telemetry(tuple(scene["lines"])) if telemetry is not None else None
        return shift_graph(scene, self.adapters, bookings=bookings, telemetry=samples,
                           max_spindle_temp_c=float(self._raw["runtime"].get("max_spindle_temp_c", 78.0)))
