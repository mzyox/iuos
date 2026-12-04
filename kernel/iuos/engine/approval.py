"""Stage verified changes and dispatch them through the operator decision boundary."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime
from threading import RLock
from time import time
from uuid import uuid4

from iuos.domain import ApprovalStatus, ApprovalTicket, SagaStatus, sha256_hex
from iuos.domain.instances import instance_key
from iuos.domain.plan_identity import plan_digest
from iuos.ports import AdapterBundle, Ring0Port
from iuos.ring0 import ApprovalTokenExpired

from ._approval_binding import _assert_versions, _token_binding
from ._approval_history import interrupted_outcome
from ._approval_prereq import PrerequisiteDecisions
from ._schedule_time import APPROVAL_WINDOW_SECONDS, parse_instant
from .graph_sync import sync_semantic_graph
from .saga import SagaWalStore, check_partial_project, control_groups, dispatch_targets, execute_saga, require_recoverable
from .saga import verification_resources
from .st_codegen import plc_resources
from .verifier import check_source_cut, verify_plan


class ApprovalCoordinator(PrerequisiteDecisions):
    def __init__(
        self, adapters: AdapterBundle, ring0: Ring0Port, wal_store: SagaWalStore,
        plant_namespace: str, max_spindle_temp_c: float = 78.0, *, history=None, sync_graph=None, verify_live=None,
        dispatch_scope=None, prerequisites=None, machine_profile=None,
    ):
        self.adapters = adapters
        self.ring0 = ring0
        self.wal_store = wal_store
        self.plant_namespace = plant_namespace
        self.max_spindle_temp_c = max_spindle_temp_c
        self._plans = {}
        self._certs = {}
        self._tickets = {}
        self._tokens = {}
        self._lock = RLock()
        self.on_resolved = None
        self.history = history
        self.prerequisites = prerequisites
        self.machine_profile = machine_profile
        self._dispatch_scope = dispatch_scope
        self._sync_graph = sync_graph
        self._verify_live = verify_live
        self.startup_reconciliation = ()
        if history is not None:
            self._tickets = history.load(ring0)
            self.startup_reconciliation = self.reconciliation()
            for ticket in tuple(self._tickets.values()):
                if ticket.status in (ApprovalStatus.PENDING, ApprovalStatus.DISPATCHING):
                    status, note, receipts = interrupted_outcome(ticket, wal_store)
                    self._finish(ticket, "kernel", status, note, receipts=receipts)

    def reconciliation(self):
        with self._lock:
            return tuple(dict(row, orphan=row["approval_id"] not in self._tickets)
                         for row in self.wal_store.scan_inflight())

    def _record_ticket(self, ticket, actor, action):
        if self.history is None:
            self.ring0.append_audit(actor, action, ticket.approval_id, sha256_hex(ticket))
        else:
            self.history.record(self.ring0, actor, action, ticket)

    def register_plan(self, plan):
        with self._lock:
            previous = self._plans.get(plan.plan_id)
            if previous is not None and plan_digest(previous) != plan_digest(plan):
                raise ValueError(f"Plan ID already registered: {plan.plan_id}")
            self._plans[plan.plan_id] = plan
        return plan

    def register_cert(self, cert):
        with self._lock:
            previous = self._certs.get(cert.cert_id)
            if previous is not None and previous != replace(cert, verified_at=previous.verified_at):
                raise ValueError(f"Certificate ID already registered: {cert.cert_id}")
            self._certs[cert.cert_id] = cert
        return cert

    def _check_dispatch(self, plan, cert):
        if plan.dispatch_executable is not True or plan.pending_external_actions or plan.assembly_rebindings:
            raise ValueError("Dispatch requires an executable plan with no pending external actions")
        if not plan.feasible or plan.status not in ("OPTIMAL", "FEASIBLE"):
            raise ValueError(f"Dispatch requires a feasible solution (solver status {plan.status})")
        if (not cert.verified or cert.smt_status != "UNSAT" or cert.plan_id != plan.plan_id
                or (cert.snapshot_id, cert.consistency) != (plan.snapshot_id, plan.consistency)
                or cert.plan_digest != plan_digest(plan) or bool(cert.structured_text) != cert.st_interlocks_proved):
            raise ValueError("A valid UNSAT certificate for this plan is required")
        order_ids, resource_ids = dispatch_targets(plan, cert)
        self._assert_reconciled_resources(resource_ids)
        read_ids = verification_resources(plan, cert)
        scope = (None, None) if plan.consistency is not None else (order_ids, read_ids)
        graph = (self._sync_graph(*scope) if self._sync_graph is not None else
                 sync_semantic_graph(self.plant_namespace, self.adapters, self.max_spindle_temp_c, order_ids, read_ids))
        check_source_cut(plan, graph, live=True)
        include_plc = bool(cert.structured_text)
        if include_plc:
            control_groups(self.adapters.control, plc_resources(plan, graph))
        fresh = (self._verify_live(plan, graph, include_plc) if self._verify_live is not None else
                 verify_plan(plan, graph, max_spindle_temp_c=self.max_spindle_temp_c, include_plc_codegen=include_plc,
                             live_recheck=True, machine_profile=self.machine_profile))
        if not fresh.verified:
            raise ValueError(f"Live verification failed ({fresh.smt_status}): {fresh.counterexample}")
        if fresh.st_proof_model != cert.st_proof_model:
            raise ValueError("Control proof or package changed after verification")
        if (fresh.cert_id, fresh.change_digest, fresh.st_sha256, fresh.structured_text, fresh.standby_resources) != (
            cert.cert_id, cert.change_digest, cert.st_sha256, cert.structured_text, cert.standby_resources,
        ):
            raise ValueError("Live inputs or PLC program differ from the approved certificate")
        _assert_versions(plan, graph, order_ids, resource_ids, include_plc)
        check_partial_project(plan, cert, graph, self.adapters.control)
        return graph

    def _stage(self, plan_id, cert_id, digest, reason, ttl_seconds, tx_id=None, *,
               operations=(), makespan_min=0, structured_text="", standby_resources=(), control_review=None,
               record_review=None, latest_decision=None, plant_timezone="", plan=None, original_ticket=None):
        if ttl_seconds <= 0:
            raise ValueError("Approval TTL must be positive")
        now = int(time())
        expires_at = now + ttl_seconds
        if latest_decision is not None:
            expires_at = min(expires_at, latest_decision)
            if expires_at <= now:
                raise ValueError("The first operation is already due. Generate a fresh plan for approval")
        # Pending approvals bind epoch 0. The lease grant has a separate fencing epoch at decision time.
        source = plan or original_ticket
        ticket = ApprovalTicket(f"approval-{uuid4()}", plan_id, cert_id, digest, expires_at,
                                snapshot_id=source.snapshot_id if source else None,
                                consistency=source.consistency if source else None,
                                reason=reason, tx_id=tx_id, operations=operations, makespan_min=makespan_min,
                                structured_text=structured_text, standby_resources=standby_resources,
                                control_reconciliation=control_review or {}, record_reconciliation=record_review or {},
                                plant_timezone=plant_timezone, makespan_s=plan.makespan_s if plan else 0,
                                ad_hoc_unavailable_windows=plan.ad_hoc_unavailable_windows if plan else (),
                                allow_tardiness=plan.allow_tardiness if plan else False,
                                tardiness_s=plan.tardiness_s if plan else {},
                                total_tardiness_s=plan.total_tardiness_s if plan else 0)
        token = self.ring0.mint_token(*_token_binding(ticket))
        self._record_ticket(ticket, "kernel", "approval.staged")
        self._tokens[ticket.approval_id] = token
        self._tickets[ticket.approval_id] = ticket
        return ticket

    def stage_dispatch(self, plan_id, cert_id, reason="", ttl_seconds=APPROVAL_WINDOW_SECONDS) -> ApprovalTicket:
        with self._lock:
            plan, cert = self._plans[plan_id], self._certs[cert_id]
            self._ordinary_dispatch(plan)
            graph = self._check_dispatch(plan, cert)
            latest_decision = None
            if plan.wall_clock_bound:
                reference = datetime.fromisoformat(graph.synced_at)
                held = {instance_key(row) for row in graph.executions.values() if row.assignment_locked()}
                starts = [parse_instant(op.starts_at, reference) for op in plan.operations
                          if instance_key(op) not in held]
                if starts:
                    latest_decision = int(min(starts).timestamp())
            return self._stage(plan_id, cert_id, cert.change_digest, reason, ttl_seconds,
                               latest_decision=latest_decision, plan=plan,
                               operations=plan.operations, makespan_min=plan.makespan_min,
                               plant_timezone=plan.plant_timezone if not plan.wall_clock_bound else "",
                               structured_text=cert.structured_text, standby_resources=cert.standby_resources)

    def _expire_if_needed(self, ticket, now=None, *, expired=None) -> ApprovalTicket:
        if ticket.status == ApprovalStatus.PENDING and (time() if now is None else now) >= ticket.expires_at_unix:
            resolved = self._record_resolution(ticket, "kernel", ApprovalStatus.EXPIRED,
                                               "Approval expired before decision", tx_id=None, receipts=())
            if expired is not None:
                expired.append(resolved)
            return resolved
        return ticket

    def _notify(self, tickets):
        callback = self.on_resolved
        if callback is not None:
            for item in tickets:
                callback(item)

    def get_ticket(self, approval_id) -> ApprovalTicket:
        expired = []
        with self._lock:
            result = self._expire_if_needed(self._tickets[approval_id], expired=expired)
        self._notify(expired)
        return result

    def list_tickets(self) -> tuple[ApprovalTicket, ...]:
        expired = []
        with self._lock:
            now = time()
            results = tuple(self._expire_if_needed(ticket, now, expired=expired) for ticket in self._tickets.values())
        self._notify(expired)
        return results

    def _recovery_snapshot(self, tx_id, *, reconcile_control=False, reconcile_records=False):
        transaction = self.wal_store.get_transaction(tx_id)
        resources = self.wal_store.resource_ids(tx_id)
        if self._is_prerequisite(transaction):
            if not resources or reconcile_control:
                raise ValueError("Prerequisite recovery requires an exact resource scope")
            review = self._service().review_recovery(self, transaction)
            return transaction, {}, review, sha256_hex((transaction, resources, {}, review))
        require_recoverable(transaction)
        if not resources:
            raise ValueError(f"Saga transaction has no recorded resources: {tx_id}")
        control, records = {}, {}
        for step in transaction.steps:
            if step.status not in (SagaStatus.RECOVERY_REQUIRED, SagaStatus.RUNNING) or step.receipt is None:
                continue
            if reconcile_control and step.adapter == "control":
                preview = self.adapters.control.recovery_preview(step.receipt)
                if not set(preview["resources"]).issubset(resources):
                    raise ValueError("The recovery lease does not cover the controller project")
                control[step.step_id] = preview
            if reconcile_records and step.adapter in ("execution", "schedule"):
                records[step.step_id] = getattr(self.adapters, step.adapter).recovery_preview(step.receipt)
        if (reconcile_control or reconcile_records) and not (control or records):
            raise ValueError("No selected PLC or APS/MES step is waiting for reconciliation")
        self.wal_store.assert_reconciled(tx_id, reviewed_steps={**control, **records})
        return transaction, control, records, sha256_hex((transaction, resources, control, records))

    def stage_recovery(self, tx_id, reason="", ttl_seconds=180, *, reconcile_control=False,
                       reconcile_records=False) -> ApprovalTicket:
        with self._lock:
            transaction, control, records, digest = self._recovery_snapshot(
                tx_id, reconcile_control=reconcile_control, reconcile_records=reconcile_records)
            return self._stage("", f"recovery-{digest}", digest, reason, ttl_seconds, tx_id,
                               control_review=control, record_review=records,
                               original_ticket=self._tickets.get(transaction.approval_id))

    def _finish(self, ticket, actor, status, note, *, tx_id=None, receipts=(), keep_on_error=False):
        with self._lock:
            resolved = self._record_resolution(ticket, actor, status, note, tx_id=tx_id, receipts=receipts,
                                               keep_on_error=keep_on_error)
        self._notify((resolved,))
        return resolved

    def _record_resolution(self, ticket, actor, status, note, *, tx_id, receipts, keep_on_error=False):
        # The WAL owns compensation credentials. Only expose the step identity on operator/MCP ticket surfaces.
        receipts = tuple(replace(r, compensation={"receipt_id": r.compensation["intent"]["idempotency_key"]})
                         if "idempotency_key" in r.compensation.get("intent", {}) else r for r in receipts
                         if r.adapter not in ("inventory_reservation", "assembly_binding"))
        ticket = replace(ticket, status=status, decision_note=note, tx_id=tx_id or ticket.tx_id, receipts=receipts)
        try:
            self._record_ticket(ticket, actor, f"approval.{status.value}")
        except Exception:
            if keep_on_error:
                self._tickets[ticket.approval_id] = ticket
                self._tokens.pop(ticket.approval_id, None)
            raise
        self._tickets[ticket.approval_id] = ticket
        self._tokens.pop(ticket.approval_id, None)
        return ticket

    def _approve(self, ticket, actor, note, *, on_progress=None):
        if ticket.cert_id.startswith("prerequisite-"):
            return self._service().approve(self, ticket, actor, note, on_progress)
        recovery = ticket.tx_id is not None
        abort_status = ApprovalStatus.RECOVERY_REQUIRED if recovery else ApprovalStatus.ROLLED_BACK
        if recovery:
            resources = self.wal_store.resource_ids(ticket.tx_id)
        else:
            plan, cert = self._plans[ticket.plan_id], self._certs[ticket.cert_id]
            _, resources = dispatch_targets(plan, cert)
            resources = self._decision_resources(ticket, resources)
        lease = self.ring0.acquire_leases(ticket.approval_id, resources, 180)
        try:
            try:
                if recovery:
                    transaction, control, records, digest = self._recovery_snapshot(
                        ticket.tx_id, reconcile_control=bool(ticket.control_reconciliation),
                        reconcile_records=bool(ticket.record_reconciliation))
                    if digest != ticket.change_digest:
                        raise ValueError("Saga recovery state changed after staging")
                else:
                    if (ticket.snapshot_id, ticket.consistency) != (plan.snapshot_id, plan.consistency):
                        raise ValueError("Approval snapshot differs from its certificate-bound candidate plan")
                    graph = self._check_dispatch(plan, cert)
                    self._check_prerequisite(ticket, plan, cert, graph)
            except Exception as exc:
                return self._finish(ticket, actor, abort_status, f"{note}\n{exc}".strip())
            if time() >= ticket.expires_at_unix:
                return self._finish(ticket, actor, ApprovalStatus.EXPIRED, note, keep_on_error=True)
            token = self._tokens[ticket.approval_id]
            try:
                if not self.ring0.verify_and_consume_token(token, *_token_binding(ticket), lease_epoch=lease.epoch):
                    raise ValueError("Ring-0 rejected the approval token")
            except ApprovalTokenExpired:
                return self._finish(ticket, actor, ApprovalStatus.EXPIRED, note, keep_on_error=True)
            except Exception as exc:
                return self._finish(ticket, actor, abort_status, f"{note}\n{exc}".strip())
            tx_id = ticket.tx_id if recovery else f"saga-{ticket.approval_id}"
            with self._lock:
                accepted = replace(ticket, status=ApprovalStatus.DISPATCHING, tx_id=tx_id, decision_note=note)
                try:
                    self._record_ticket(accepted, actor, "approval.dispatching")
                except Exception:
                    aborted = replace(ticket, status=abort_status,
                                      decision_note=f"{note}\nDecision could not be recorded; no external write started".strip())
                    self._tickets[ticket.approval_id] = aborted
                    self._tokens.pop(ticket.approval_id, None)
                    raise
                self._tickets[ticket.approval_id] = accepted
            try:
                scope = self._dispatch_scope(tx_id, None if recovery else plan) if self._dispatch_scope else nullcontext()
                with scope:
                    if recovery:
                        result = self._recover(transaction, ticket, control, records, on_progress)
                    else:
                        result = execute_saga(tx_id, ticket.approval_id, plan, cert, graph, self.adapters, self.wal_store,
                                              on_progress=on_progress, coordinator=self)
            except Exception as exc:
                return self._finish(ticket, actor, ApprovalStatus.RECOVERY_REQUIRED, f"{note}\n{exc}".strip(),
                                    tx_id=tx_id, keep_on_error=True)
            return self._finish(ticket, actor, ApprovalStatus(result.status.value), note, tx_id=tx_id,
                                receipts=tuple(step.receipt for step in result.steps if step.receipt is not None),
                                keep_on_error=True)
        finally:
            self.ring0.release_leases(lease.holder_id, lease.epoch)

    def decide(self, approval_id, approved: bool, actor: str, decision_note="", *, on_progress=None) -> ApprovalTicket:
        resolved = None
        with self._lock:
            ticket = self._tickets[approval_id]
            if ticket.status != ApprovalStatus.PENDING:
                raise ValueError(f"Approval is already resolved: {ticket.status.value}")
            if time() >= ticket.expires_at_unix:
                resolved = self._record_resolution(ticket, actor, ApprovalStatus.EXPIRED, decision_note,
                                                   tx_id=None, receipts=())
            elif not approved:
                resolved = self._record_resolution(ticket, actor, ApprovalStatus.REJECTED, decision_note,
                                                   tx_id=None, receipts=())
            else:
                verifying = replace(ticket, status=ApprovalStatus.DISPATCHING)
                self._tickets[approval_id] = verifying
        if resolved is not None:
            self._notify((resolved,))
            return resolved
        try:
            return self._approve(ticket, actor, decision_note, on_progress=on_progress)
        finally:
            with self._lock:
                if self._tickets[approval_id] is verifying:
                    self._tickets[approval_id] = ticket
