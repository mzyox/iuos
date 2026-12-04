"""Operator-only preparation and the second decision on a newly proven cut."""
from ._schedule_time import APPROVAL_WINDOW_SECONDS


class PrerequisiteDecisions:
    prerequisites = None

    def _service(self):
        if self.prerequisites is None:
            raise ValueError("This station has no accepted prerequisite ports")
        return self.prerequisites

    def stage_prerequisites(self, plan_id, cert_id, reason="", ttl_seconds=APPROVAL_WINDOW_SECONDS, *,
                            owner, retain_until_unix):
        with self._lock:
            return self._service().stage(self, plan_id, cert_id, reason, ttl_seconds,
                                         owner=owner, retain_until_unix=retain_until_unix)

    def stage_linked_dispatch(self, approval_id, reason="", ttl_seconds=APPROVAL_WINDOW_SECONDS):
        with self._lock:
            return self._service().stage_dispatch(self, approval_id, reason, ttl_seconds)

    def _ordinary_dispatch(self, plan):
        from ._prerequisites import guard_dispatch
        guard_dispatch(self, plan)

    def _decision_resources(self, ticket, resources):
        from ._prerequisites import linked_resources
        extra = linked_resources(self, ticket)
        if self.prerequisites is None and not extra:
            return resources
        orders = {"order:" + op.order_id for op in ticket.operations}
        return tuple(sorted(set(resources).union(extra, orders)))

    def _check_prerequisite(self, ticket, plan, cert, graph):
        if "prerequisite" in ticket.record_reconciliation:
            if cert.structured_text:
                from ._prerequisites import _control
                _control(self, plan, cert, graph)
            self._service().check_link(self, ticket, plan, cert)
        else:
            self._ordinary_dispatch(plan)

    def _assert_reconciled_resources(self, resources):
        if self.history is None:
            return
        at_boot = {row["tx_id"] for row in self.startup_reconciliation}
        for row in self.reconciliation():
            if row["orphan"] or row["unknown_steps"] or row["tx_id"] in at_boot:
                if not row["resource_ids"] or set(row["resource_ids"]).intersection(resources):
                    raise ValueError("Dispatch touches resources quarantined for saga reconciliation")

    @staticmethod
    def _is_prerequisite(transaction):
        return any(step.adapter in ("inventory_reservation", "assembly_binding") for step in transaction.steps)

    def _recover(self, transaction, ticket, control, records, on_progress):
        from .saga import recover_saga
        if self._is_prerequisite(transaction):
            return self._service().recover(self, transaction, ticket.approval_id, on_progress)
        return recover_saga(transaction, self.adapters, self.wal_store, on_progress=on_progress,
                            recovery_approval_id=ticket.approval_id, reviewed_steps={**control, **records})

def dispatch_guard(coordinator, tx_id, approval_id, plan, cert, graph, adapters, wal):
    """Confirmed claims require the consumed second ticket and the exact first transaction."""
    from iuos.domain import ApprovalStatus
    from iuos.domain.confirmed_claims import ConfirmedGraph
    from iuos.domain.strategy_coverage import COVERAGE_CONFIRMED
    if (plan.dispatch_executable is not True or plan.pending_external_actions or plan.assembly_rebindings
            or not plan.feasible or plan.status not in ("OPTIMAL", "FEASIBLE")):
        raise ValueError("No executable dispatch with unresolved or infeasible work")
    confirmed = plan.constraint_coverage_version == COVERAGE_CONFIRMED
    if not confirmed and not isinstance(graph, ConfirmedGraph):
        return None
    from .approval import ApprovalCoordinator
    if (not confirmed or not isinstance(graph, ConfirmedGraph) or not isinstance(coordinator, ApprovalCoordinator)
            or coordinator.wal_store is not wal or coordinator.adapters is not adapters
            or graph.prerequisite_tx_id == tx_id or tx_id != "saga-" + approval_id):
        raise ValueError("A linked prerequisite decision is required")

    def recheck():
        with coordinator._lock:
            ticket = coordinator._tickets.get(approval_id)
            parent = coordinator._tickets.get(ticket.record_reconciliation.get("prerequisite")) if ticket else None
            if (not parent or parent.tx_id != graph.prerequisite_tx_id or ticket.tx_id != tx_id
                    or ticket.status != ApprovalStatus.DISPATCHING or ticket.cert_id != cert.cert_id
                    or ticket.plan_id != plan.plan_id or coordinator._plans.get(plan.plan_id) is not plan
                    or coordinator._certs.get(cert.cert_id) is not cert):
                raise ValueError("Missing or changed linked prerequisite decision")
        coordinator._service().check_link(coordinator, ticket, plan, cert)
    return recheck
