"""Bind the local verification scope and independently check the native cut."""

from datetime import UTC, datetime
from pathlib import Path
from threading import RLock

from iuos.adapters import OptimisticLockError
from iuos.adapters.erpnext_inventory import ERPNextInventoryAdapter
from iuos.app.config import RuntimeConfig, load_config
from iuos.domain import sha256_hex
from southbound_kit.mock_receiver.wire import base_url

from .dispatch_auth import WorkstationLink
from . import events
from .ledger import Conflict, Ledger
from .probes import local_control, templates
from .snapshot import filter_view, project, source_for
from .stock import native_stock


DOMAINS = dict(erp_order="order", capp_process="process", wms_inventory="inventory", aps_schedule="schedule",
               mes_execution="execution", scada_telemetry="telemetry", plc_control="control")


class NativeBridge:
    def __init__(self, config, ledger_path, test_order_id, receiver_url=None, workstation_dispatch=None,
                 environment_mode=None):
        self.config = config if isinstance(config, RuntimeConfig) else load_config(config)
        raw = self.config.raw_config
        default = "validation" if test_order_id else "production"
        self.environment_mode = environment_mode or raw.get("southbound", {}).get("environment_mode", default)
        if self.environment_mode not in ("production", "validation"):
            raise ValueError("未知南向环境模式")
        if self.environment_mode == "validation" and (
                raw["runtime"].get("compose_project") != "iuos-auto-validation"
                or raw["frepple"]["base_url"] != "http://127.0.0.1:38085"
                or raw["erpnext"]["base_url"] != "http://127.0.0.1:38080"
                or ("openplc" in raw and not local_control(raw))):
            raise ValueError("验收写仅限指定的本机四容器验证栈")
        self.test_order_id = test_order_id if self.environment_mode == "validation" else None
        key_name = raw.get("southbound", {}).get("dispatch_key_env")
        self.dispatch_link = WorkstationLink(key_name) if key_name else None
        self.workstation_dispatch = workstation_dispatch or self.dispatch_link
        self.receiver_url = base_url(receiver_url) if receiver_url else None
        self.callback_url = ""
        self.source = source_for(self.config)
        self.lock = RLock()
        self.push_lock = RLock()
        path = ledger_path or Path(self.config.state_dir) / "southbound.sqlite3"
        self.ledger = Ledger(path, self.config.plant_namespace)

    def declaration(self):
        matrix = {}
        for domain, port in DOMAINS.items():
            read = getattr(self.source.adapters, port, None) is not None
            if hasattr(self.source, "read") and port in ("process", "inventory"):
                read = True
            write = read and port in ("execution", "schedule", "control")
            allowed = self.workstation_dispatch is not None or (bool(self.test_order_id)
                       and (port != "control" or local_control(self.config.raw_config)))
            matrix[domain] = dict(read=read, write=write and allowed, version_conflict=write and allowed,
                                  compensate=write and allowed)
        return dict(protocol_version="1.0", schema_version="1.0", environment_mode=self.environment_mode,
                    declared_capabilities=matrix)

    def health(self):
        checks = self.source.health()
        domains = {key: {"ready": status.ready, "detail": status.detail} for key, status in checks.items()}
        if hasattr(self.source, "read"):
            domains["process"] = {**domains["schedule"], "source": "frePPLe routing and ERPNext shift rules"}
            domains["inventory"] = {**domains["order"], "source": "ERPNext shift requirements and supplies"}
        for name in DOMAINS.values():
            domains.setdefault(name, {"ready": False, "available": False, "detail": "当前厂区未配置此端口"})
        return {"domains": domains, "plant_namespace": self.config.plant_namespace, "data_origin": "native",
                **self.declaration()}

    def _read(self, orders=None):
        graph = self.source.sync_graph() if orders is None else self.source.sync_graph(orders)
        if graph.plant_namespace != self.config.plant_namespace:
            raise ValueError("原生读取结果属于其他厂区")
        view = project(graph, self.config.raw_config)
        port = getattr(self.source.adapters, "inventory", None)
        if isinstance(port, ERPNextInventoryAdapter):
            view["materials"] = native_stock(port, graph, self.config.raw_config.get("inventory", {}))
            stock_version = sha256_hex(view["materials"])
            view["revisions"].update({"inventory:wire": stock_version, "inventory:stock": stock_version})
        return view

    def _cut(self, orders):
        full = self._read()
        if orders is None or not isinstance(getattr(self.source.adapters, "inventory", None), ERPNextInventoryAdapter):
            return full, None
        scoped = self._read(orders)
        return full, scoped["materials"]

    def snapshot(self, order_ids=None, resource_ids=None, *, publish_samples=False):
        plant = self.config.plant_namespace
        for _ in range(2):
            try:
                initial, prior_stock = self._cut(order_ids)
                as_of = datetime.now(UTC).isoformat(timespec="seconds")
                view, stock = self._cut(order_ids)
                if initial["revisions"] != view["revisions"] or prior_stock != stock:
                    continue
                break
            except OptimisticLockError:
                continue
        else:
            raise Conflict("读取期间原生版本发生漂移", code="SNAPSHOT_DRIFT")
        captured = datetime.now(UTC).isoformat(timespec="seconds")
        scoped = order_ids is not None or resource_ids is not None
        heads = events.capture(self.ledger, view, captured, publish_samples)
        view["conformance"] = templates(self, view)
        view["pending_transactions"] = self.ledger.unresolved()
        if scoped:
            if stock is not None:
                view["materials"] = stock
                view["revisions"]["inventory:wire"] = sha256_hex(stock)
            filter_view(view, order_ids, resource_ids)
        view.update(protocol_version="1.0", schema_version="1.0", plant_namespace=plant, source_id=plant,
                    captured_at=captured, as_of=as_of, consistency="revision_checked", event_watermarks=heads)
        sid = sha256_hex(dict(view=view, order_ids=order_ids, resource_ids=resource_ids))
        if not scoped and self.ledger.load("snapshot", sid) is None:
            self.ledger.begin("snapshot", sid, sid, view["revisions"])
        view["snapshot_id"] = sid
        return view
