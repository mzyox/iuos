"""Wire the native ports and engine together for the kernel transports."""

from dataclasses import dataclass, field
from functools import partial
from os import environ
from pathlib import Path
from secrets import token_urlsafe
from threading import RLock

from iuos.adapters import build_native_adapters
from iuos.adapters.http_client import AdapterError
from iuos.adapters.planning import PortSource, ShiftSource, planning_source
from iuos.adapters.southbound_ports import SouthboundSource
from iuos.domain import CandidatePlan, SemanticGraph
from iuos.engine import ApprovalCoordinator, ApprovalHistory, SagaWalStore, sync_semantic_graph
from iuos.ports import AdapterBundle, Ring0Port
from iuos.ring0 import RustRing0Bridge

from .config import RuntimeConfig, check_approval_policy, read_adapter_credentials
from .dsh_bridge import DshSdkBridge
from .events import EventBus
from .execution_api import reconcile_executions
from ._reports import ReportArchive


_ROOT = Path(__file__).resolve().parents[3]


@dataclass(slots=True)
class KernelRuntime:
    config: RuntimeConfig
    adapters: AdapterBundle
    ring0: Ring0Port
    wal_store: SagaWalStore
    coordinator: ApprovalCoordinator
    events: EventBus
    dsh_bridge: DshSdkBridge
    approval_secret: str = field(repr=False)
    plans: dict[str, CandidatePlan] = field(default_factory=dict, init=False, repr=False)
    plan_snapshots: dict[str, SemanticGraph] = field(default_factory=dict, init=False, repr=False)
    plan_wire_cuts: dict[str, dict] = field(default_factory=dict, init=False, repr=False)
    # The engine's Z3 calls share its default context across request threads.
    operation_lock: RLock = field(default_factory=RLock, init=False, repr=False)
    last_full_snapshot: SemanticGraph | None = field(default=None, init=False, repr=False)
    source: PortSource | ShiftSource = field(repr=False)
    verified_plan_id: str = field(default="", init=False)
    latest_plan: CandidatePlan | None = field(default=None, init=False, repr=False)
    reports: ReportArchive = field(default_factory=ReportArchive, init=False, repr=False)

    def sync_snapshot(self, order_ids=None, resource_ids=None):
        graph = self.source.sync_graph(order_ids, resource_ids)
        if order_ids is None and resource_ids is None:
            self.last_full_snapshot = graph
        return graph

    def planning_cut(self, order_ids):
        if isinstance(self.source, SouthboundSource):
            graph, view = self.source.read_cut(order_ids)
            prior = self.plan_wire_cuts.get(graph.snapshot_id)
            if prior is not None and prior != view:
                raise ValueError("Southbound snapshot identifier was reused with different wire contents")
            if order_ids is None:
                self.last_full_snapshot = graph
            return graph, view
        return self.sync_snapshot(order_ids), None

    def prime_cockpit(self):
        if self.last_full_snapshot is None:
            try:
                self.sync_snapshot()
            except Exception:
                pass  # An unrelated adapter outage must not block scoped approval or recovery.

    def cockpit_snapshot(self):
        if not self.operation_lock.acquire(blocking=False):
            if self.last_full_snapshot is None:
                raise RuntimeError("Waiting for the first complete plant snapshot")
            return self.last_full_snapshot, True
        try:
            return self.sync_snapshot(), False
        finally:
            self.operation_lock.release()

    def close(self):
        try:
            self.dsh_bridge.close()
        finally:
            with self.operation_lock:
                self.ring0.close()
                self.coordinator.history.close()


def _secret_envs(raw_config):
    names = set()
    for section in raw_config.values():
        if hasattr(section, "items"):
            names.update(val for key, val in section.items() if key.endswith("_env") and isinstance(val, str) and val)
    return tuple(sorted(names))


def build_runtime(
    config: RuntimeConfig, *, adapters: AdapterBundle | None = None,
    ring0: Ring0Port | None = None, approval_secret: str | None = None, prerequisites=None,
) -> KernelRuntime:
    check_approval_policy(config.raw_config["runtime"])
    if approval_secret is None:
        approval_secret = environ.get("IUOS_APPROVAL_TOKEN") or token_urlsafe(32)
    if not approval_secret:
        raise ValueError("The operator approval token must be nonempty")
    credentials = read_adapter_credentials(config)

    def default_source():
        ports = adapters or build_native_adapters(config.raw_config, credential_fallback=credentials)
        return PortSource(ports, partial(sync_semantic_graph, config.plant_namespace, ports, config.max_spindle_temp_c,
                                         shift_start=config.shift_start, plant_timezone=config.timezone,
                                         shift_started_at=config.raw_config["runtime"].get("shift_started_at")))

    if "adapter_url" in config.raw_config.get("southbound", {}):
        if adapters is not None:
            raise ValueError("Cannot mix native ports and southbound.adapter_url")
        source = SouthboundSource(config)
    else:
        source = planning_source(config.planning_model, config.raw_config, credentials, config.plant_namespace,
                                 adapters, default=default_source)
    profile = config.raw_config.get("control_machine")
    if profile is not None:
        if set(profile) != {"specs"} or not callable(getattr(source.adapters.control, "machine_build", None)):
            raise ValueError("Machine control requires a mapped controller and reproducible packaging")
        profile = (profile["specs"], source.adapters.control.machine_build)
    if ring0 is None:
        ring0 = RustRing0Bridge(config.ring0_dll)
    wal_store = SagaWalStore(Path(config.state_dir) / "saga_wal.sqlite3")
    history = ApprovalHistory(wal_store.db_path)
    try:
        coordinator = ApprovalCoordinator(source.adapters, ring0, wal_store, config.plant_namespace,
                                          config.max_spindle_temp_c, history=history, prerequisites=prerequisites,
                                          sync_graph=source.sync_graph, machine_profile=profile,
                                          dispatch_scope=source.client.authorized if isinstance(source, SouthboundSource) else None)
    except BaseException:
        history.close()
        raise
    events = EventBus()
    coordinator.on_resolved = lambda ticket: events.publish("approval.resolved", ticket)
    bridge = DshSdkBridge(config.state_dir, _ROOT, events, lambda: f"http://{config.host}:{config.port}/mcp",
                          redacted_env=_secret_envs(config.raw_config), config_file=config.agent_config_file)
    runtime = KernelRuntime(config, source.adapters, ring0, wal_store, coordinator, events, bridge, approval_secret,
                            source=source)
    try:
        reconcile_executions(runtime)
    except (AdapterError, OSError):
        # Retry pending read-backs before the next operator transition when MES is online.
        pass
    except BaseException:
        runtime.close()
        raise
    return runtime
