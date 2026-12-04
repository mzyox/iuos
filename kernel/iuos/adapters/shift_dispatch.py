"""Native software ports for dispatching a shift."""

from functools import partial

from iuos.domain import sha256_hex
from iuos.domain.shift_time import shift_orders
from iuos.ports import AdapterBundle

from .shift_snapshot import _connection, _erp_inputs, _probe
from .erpnext_dispatch import ERPNextDispatchAdapter
from .frepple_aps import FreppleApsAdapter
from ._ot_config import build_telemetry, credential, resource_aliases


class ShiftOrderAdapter:
    def __init__(self, settings, connection, plant):
        self.settings, self.connection, self.plant = settings, connection, plant

    def read_orders(self, order_ids=None):
        if order_ids is not None and not order_ids:
            return ()
        scene = _erp_inputs(self.settings, self.connection, self.plant)
        return shift_orders(scene, order_ids)

    def read_snapshot(self, order_ids=None):
        orders = self.read_orders(order_ids)
        return orders, {order.order_id: sha256_hex(order) for order in orders}

    def read_versions(self, order_ids):
        return self.read_snapshot(order_ids)[1]

    def health(self):
        return _probe("ERPNext", self.read_orders)


def build_shift_adapters(config, credentials, plant):
    erp = _connection(config["erpnext"], credentials, ("api_key", "api_secret"))
    aps = _connection(config["frepple"], credentials, ("username", "password"))
    return AdapterBundle(
        order=ShiftOrderAdapter(config["erpnext"], erp, plant), process=None,
        schedule=FreppleApsAdapter(**aps, order_prefix=f"{plant}:", operation_prefix=f"{plant}:op:",
                                   explicit_quantity=True),
        execution=ERPNextDispatchAdapter(**erp, site_host=config["erpnext"].get("site_host", "frontend"),
                                         plant_namespace=plant),
        telemetry=build_telemetry(config, partial(credential, credentials), resource_aliases(config)), control=None,
    )
