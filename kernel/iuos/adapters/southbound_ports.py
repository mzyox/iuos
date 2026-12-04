"""Seven kernel ports backed by one configured protocol v1 plane B authority."""

from iuos.ports import AdapterBundle

from .planning import PortSource
from .shift_erp import PROTOCOL
from .southbound_client import PlaneB
from .southbound_graph import graph_from_cut, observations
from .southbound_planning import inventory_inputs
from .southbound_records import allocations, executions, work
from .southbound_writes import Writable


def _rows(rows, ids, field):
    return tuple(r for r in rows.values() if ids is None or getattr(r, field) in ids)


def _versions(view, target, ids):
    return {key: view["revisions"][target + ":" + key] for key in ids}


class ReadPort:
    def __init__(self, client, target):
        self.client, self.target = client, target

    def health(self):
        return self.client.health()[self.target]


class Order(ReadPort):
    def read_snapshot(self, order_ids=None):
        view = self.client.snapshot()
        selected = _rows(work(view)[0], order_ids, "order_id")
        return selected, _versions(view, self.target, [o.order_id for o in selected])

    def read_orders(self, order_ids=None):
        return self.read_snapshot(order_ids)[0]

    def read_versions(self, order_ids):
        return self.read_snapshot(order_ids)[1]


class Process(ReadPort):
    def read_processes(self, process_ids=None):
        return _rows(work(self.client.snapshot())[1], process_ids, "process_id")


class Inventory(ReadPort):
    def read_snapshot(self, orders, processes, executions, shift_started_at, plant_timezone):
        view = self.client.snapshot()
        return inventory_inputs(view), {k: v for k, v in view["revisions"].items() if k.startswith("inventory:")}

    def read_versions(self, *args):
        return self.read_snapshot(*args)[1]


class Records(Writable):
    def read_versions(self, ids):
        return _versions(self.client.snapshot(), self.target, ids) if ids else {}

    def read_snapshot(self, order_ids):
        if not order_ids:
            return (), {}
        view = self.client.snapshot()
        return _rows(self.decode(view), order_ids, "order_id"), _versions(view, self.target, order_ids)


class Schedule(Records):
    decode = staticmethod(allocations)
    write_allocations = Writable.write

    def read_allocations(self, order_ids=None):
        return _rows(allocations(self.read_for_dispatch()), order_ids, "order_id")

    def read_resources(self, resource_ids=None):
        graph = graph_from_cut(self.client.snapshot(), self.client.limit, self.client.stale_seconds)
        return _rows(graph.resources, resource_ids, "resource_id")


class Execution(Records):
    tracks_window = True
    decode = staticmethod(executions)
    write_executions = Writable.write

    def read_executions(self, order_ids=None):
        return _rows(executions(self.read_for_dispatch()), order_ids, "order_id")


class Telemetry(ReadPort):
    def read_telemetry(self, resource_ids=None):
        samples, _ = observations(self.client.snapshot(), self.client.stale_seconds)
        return tuple(s for s in samples if resource_ids is None or s.resource_id in resource_ids)


class Control(Writable):
    def require_dispatchable(self):
        desc = self.client.description()
        cap = desc["declared_capabilities"]["plc_control"]
        if not (all(cap.values()) and desc["domains"]["control"]["ready"]):
            raise ValueError("Southbound PLC does not declare a ready, version-checked and reversible write port")

    apply_program = Writable.write

    def read_control(self, resource_ids=None):
        return _rows(observations(self.read_for_dispatch(), self.client.stale_seconds)[1], resource_ids, "resource_id")

    def controller_groups(self, resource_ids):
        self.require_dispatchable()
        groups = set()
        for r in self.read_control(resource_ids):
            group = set(r.project_resources or [r.resource_id])
            if group - set(resource_ids):
                raise ValueError("Requested control lease omits members of a shared project")
            groups.add(tuple(sorted(group)))
        if set(resource_ids) != {rid for group in groups for rid in group}:
            raise ValueError("Missing control read-back for requested resource")
        return tuple(sorted(groups))


class SouthboundSource(PortSource):
    def __init__(self, config):
        self.client = PlaneB(config.raw_config["southbound"], config.plant_namespace,
                             PROTOCOL["model_aliases"].get(config.planning_model, config.planning_model),
                             config.max_spindle_temp_c, config.raw_config["southbound"].get(
                                 "poll_stale_seconds", config.raw_config.get("fuxa", {}).get("poll_stale_seconds", 10)))
        c = self.client
        ports = AdapterBundle(Order(c, "order"), Process(c, "process"), Schedule(c, "schedule"),
                              Execution(c, "execution"), Telemetry(c, "telemetry"), Control(c, "control"),
                              Inventory(c, "inventory"))
        super().__init__(ports, self._sync)

    def health(self):
        return self.client.health()

    def _sync(self, order_ids=None, resource_ids=None):
        graph, _ = self.read_cut(order_ids, resource_ids)
        return graph

    def read_cut(self, order_ids=None, resource_ids=None):
        # An unfiltered cut preserves shared occupancy and the complete revision vector.
        view = self.client.snapshot()
        graph = graph_from_cut(view, self.client.limit, self.client.stale_seconds)
        for ids, records in ((order_ids, graph.orders), (resource_ids, graph.resources)):
            if ids and set(ids) - records.keys():
                raise ValueError("Unknown order or resource in southbound snapshot")
        return graph, view
