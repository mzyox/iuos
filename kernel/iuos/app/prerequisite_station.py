"""Composition for a trusted v1.1 source and site-local authoritative ports."""
from copy import deepcopy

from iuos.adapters.southbound_client import validate_wire
from iuos.adapters.southbound_graph import graph_from_cut
from iuos.engine import plan_schedule, verify_plan
from iuos.engine._prereq_actions import prepare_actions
from iuos.engine._prereq_projection import confirmed_graph
from iuos.engine._prerequisites import Prerequisites


class WorkstationSource:
    """The trusted host supplies a cache-bypassing full cut and a separate capability lookup."""

    def __init__(self, capture, ports, capabilities, *, stale_seconds, approval_lead_seconds):
        self.capture, self.ports, self.capabilities = capture, ports, capabilities
        self.stale_seconds = stale_seconds
        self.approval_lead_seconds = approval_lead_seconds

    def read(self):
        first = deepcopy(self.capture())
        second = self.capture()
        if first != second:
            raise ValueError("Source changed during cross-participant capture")
        wire, mapping = first
        validate_wire("1.1", "snapshot", wire)
        if (wire["consistency"] != "revision_checked" or wire.get("pending_transactions")
                or set(mapping) - {"inventory", "assembly"}):
            raise ValueError("A stable v1.1 revision vector and explicit mappings are required")
        return wire, mapping

    def prepare(self, plan, cert):
        wire, mapping = self.read()
        return prepare_actions(plan, wire, capabilities=self.capabilities(), **mapping)

    def attach(self, runtime):
        coordinator = runtime.coordinator
        if coordinator.prerequisites is not None:
            raise ValueError("Prerequisite station already installed")
        plant = runtime.config.plant_namespace
        limit = runtime.config.max_spindle_temp_c

        def graph(*_):
            wire, _mapping = self.read()
            if wire["plant_namespace"] != plant:
                raise ValueError("Wrong station plant")
            cut = graph_from_cut(wire, limit, self.stale_seconds)
            if not (wire.get("inventory_reservations") or wire.get("assembly_bindings")):
                return cut
            from iuos.engine._prerequisites import retention_alerts
            # Select one entire retained order set. Never trim facts from a wider cut
            # or combine two independent approvals into one authorization.
            orders = {row["order_id"] for row in wire["orders"]}
            claims = [claim for claim in retention_alerts(coordinator) if orders.intersection(claim["orders"])]
            if len(claims) != 1 or set(claims[0]["orders"]) != orders:
                raise ValueError("A unique approved transaction is required for this cut")
            return confirmed_graph(cut, runtime.wal_store.get_transaction(claims[0]["tx_id"]))

        def replan(first, *, include_plc_codegen=False):
            cut = graph()
            if first is not None and getattr(cut, "prerequisite_tx_id", None) != first.tx_id:
                raise ValueError("The new cut is unrelated to the prerequisite approval")
            if first is not None:
                include_plc_codegen = first.record_reconciliation.get("include_plc_codegen", False)
            plan = plan_schedule(cut, approval_lead_seconds=self.approval_lead_seconds)
            cert = verify_plan(plan, cut, max_spindle_temp_c=limit, include_plc_codegen=include_plc_codegen,
                               machine_profile=coordinator.machine_profile)
            if not cert.verified or bool(cert.structured_text) is not include_plc_codegen:
                raise ValueError("The fresh plan could not be independently verified")
            return plan, cert

        with runtime.operation_lock:
            coordinator.prerequisites = Prerequisites(self.prepare, replan, self.ports, capabilities=self.capabilities)
            coordinator._sync_graph = graph
        return replan
