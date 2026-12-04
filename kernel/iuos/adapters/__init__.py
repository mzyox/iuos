"""Native industrial adapters and their configuration boundary."""

from functools import partial
from typing import Any, Mapping

from iuos.ports import AdapterBundle

from .erpnext_capp import ERPNextCappAdapter
from .erpnext_mes import ERPNextMesAdapter
from .erpnext_inventory import ERPNextInventoryAdapter
from .erpnext_order import ERPNextOrderAdapter
from .frepple_aps import FreppleApsAdapter
from ._ot_config import build_control, build_telemetry, credential, resource_aliases
from .fuxa_scada import FuxaScadaAdapter
from .http_client import (
    AdapterError, HttpResponse, HttpTransport, OptimisticLockError,
    ReadBackMismatchError, UrllibHttpTransport, basic_auth_headers, erpnext_headers,
)
from .openplc import (
    ModbusTcpTransport, OpenPlcAdapter, SocketModbusTransport,
    build_read_holding_registers_frame, parse_holding_registers_response,
)

__all__ = (
    "AdapterError", "ERPNextCappAdapter", "ERPNextInventoryAdapter", "ERPNextMesAdapter", "ERPNextOrderAdapter",
    "FreppleApsAdapter", "FuxaScadaAdapter", "HttpResponse", "HttpTransport",
    "ModbusTcpTransport", "OpenPlcAdapter", "OptimisticLockError", "ReadBackMismatchError",
    "SocketModbusTransport", "UrllibHttpTransport", "basic_auth_headers",
    "build_native_adapters", "build_read_holding_registers_frame", "erpnext_headers",
    "parse_holding_registers_response",
)


def build_native_adapters(
    config: Mapping[str, Any], *, transport: HttpTransport | None = None,
    modbus: ModbusTcpTransport | None = None, credential_fallback: Mapping[str, str] | None = None,
) -> AdapterBundle:
    from .planning import planning_model

    planning_model(config.get("runtime", {}), config)
    secret = partial(credential, credential_fallback or {})
    erp, aps = config["erpnext"], config["frepple"]
    shift_start = config.get("runtime", {}).get("shift_start", "08:00")
    plant_timezone = config.get("runtime", {}).get("timezone", "UTC")
    aliases = resource_aliases(config)
    shared = transport if transport is not None else UrllibHttpTransport()
    erp_args = (erp["base_url"], secret(erp, "api_key"), secret(erp, "api_secret"),
                erp.get("site_host", "frontend"))
    telemetry = build_telemetry(config, secret, aliases, shared)
    control = build_control(config, secret, aliases, transport, modbus)
    if "inventory" in config:
        return _inventory_bundle(config, erp_args, shared, aliases, secret, telemetry, control)
    return AdapterBundle(
        order=ERPNextOrderAdapter(*erp_args, shift_start=shift_start, plant_timezone=plant_timezone, transport=shared,
                                 custom_order_fields=erp.get("custom_order_fields", False)),
        process=ERPNextCappAdapter(*erp_args, transport=shared),
        schedule=FreppleApsAdapter(aps["base_url"], secret(aps, "username"), secret(aps, "password"),
                                   shift_start=shift_start, plant_timezone=plant_timezone, resource_aliases=aliases,
                                   transport=shared),
        execution=ERPNextMesAdapter(*erp_args, transport=shared, resource_aliases=aliases,
                                    site_timezone=erp.get("timezone", plant_timezone)),
        telemetry=telemetry, control=control,
    )


def _inventory_bundle(config, erp_args, shared, aliases, secret, telemetry, control):
    settings, stock, aps = config["runtime"], config["inventory"], config["frepple"]
    plant = settings["plant_namespace"]
    if not plant or not aliases or any(not name.startswith(plant + ":") for name in aliases):
        raise AdapterError("Native inventory requires plant-scoped resource_aliases")
    warehouses, wip = stock.get("source_warehouses"), stock.get("wip_warehouse")
    if (not isinstance(warehouses, (list, tuple)) or not warehouses or not isinstance(wip, str)
            or not wip.strip() or wip in warehouses or any(not isinstance(x, str) or not x.strip() for x in warehouses)):
        raise AdapterError("Configure distinct source_warehouses and wip_warehouse")
    zone = settings.get("timezone", "UTC")
    times = dict(shift_start=settings.get("shift_start", "08:00"), plant_timezone=zone)
    scope = dict(plant_namespace=plant, site_timezone=config["erpnext"].get("timezone", zone))
    return AdapterBundle(
        order=ERPNextOrderAdapter(*erp_args, **times, **scope, transport=shared),
        process=ERPNextCappAdapter(*erp_args, transport=shared),
        inventory=ERPNextInventoryAdapter(*erp_args, source_warehouses=tuple(warehouses),
                                          wip_warehouse=wip, transport=shared),
        execution=ERPNextMesAdapter(*erp_args, **scope, transport=shared),
        schedule=FreppleApsAdapter(aps["base_url"], secret(aps, "username"), secret(aps, "password"),
                                   **times, resource_aliases=aliases, order_prefix=plant + ":",
                                   operation_prefix=plant + ":op:", transport=shared),
        telemetry=telemetry, control=control,
    )
