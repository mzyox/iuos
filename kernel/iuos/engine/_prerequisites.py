"""Operator-only prerequisite decisions and a separate fresh-cut dispatch approval."""

from dataclasses import replace
from time import time
from uuid import uuid4

from iuos.domain import ApprovalStatus as A, SagaStatus, sha256_hex
from iuos.domain.instances import instance_key
from iuos.domain.plan_identity import plan_digest
from iuos.domain.strategy_coverage import COVERAGE_CONFIRMED
from iuos.domain.execution_capability import CapabilityTable
from iuos.ring0 import ApprovalTokenExpired

from ._approval_binding import _token_binding
from ._prereq_actions import MES, WMS, require
from ._prereq_projection import exact_claims
from ._prereq_saga import compensate, execute, recheck, review
from ._schedule_time import parse_instant
from .saga import check_partial_project, control_groups, dispatch_targets
from .st_codegen import plc_resources, split_plc_programs
from .verifier import check_source_cut, verify_plan


def _active(coordinator):
    with coordinator._lock:
        tickets = tuple(coordinator._tickets.values())
    closed = {t.record_reconciliation.get("prerequisite") for t in tickets if t.status == A.COMMITTED}
    closed.update(t.record_reconciliation.get("original_approval_id") for t in tickets
                  if t.status == A.ROLLED_BACK and "prerequisite_recovery" in t.record_reconciliation)
    return tuple(t for t in tickets if t.cert_id.startswith("prerequisite-") and t.approval_id not in closed
                 and (t.status in (A.COMMITTED, A.RECOVERY_REQUIRED, A.DISPATCHING)
                      or t.status == A.PENDING and t.expires_at_unix > time()))


def guard_dispatch(coordinator, plan, *, exclude=None):
    require(exclude or plan.constraint_coverage_version != COVERAGE_CONFIRMED,
            "A confirmed-claim plan requires its own linked dispatch decision")
    orders, _ = dispatch_targets(plan)
    for ticket in _active(coordinator):
        if ticket.approval_id != exclude:
            affected = ticket.record_reconciliation["orders"]
            require(ticket.plan_id != plan.plan_id and not set(orders).intersection(affected),
                    "A prerequisite transaction requires a linked dispatch decision")


def retention_alerts(coordinator, now=None):
    """A denied or expired dispatch never implicitly authorizes release of a retained claim."""
    instant = time() if now is None else now
    alerts = []
    with coordinator._lock:
        for ticket in _active(coordinator):
            if ticket.status != A.COMMITTED:
                continue
            review = ticket.record_reconciliation
            alerts.append(dict(approval_id=ticket.approval_id, tx_id=ticket.tx_id, owner=review["owner"],
                               retain_until_unix=review["retain_until_unix"], orders=review["orders"],
                               deadline_elapsed=instant >= review["retain_until_unix"], action="retain_and_alert"))
    return tuple(alerts)


def linked_resources(coordinator, ticket):
    parent = ticket.record_reconciliation.get("prerequisite")
    if not parent:
        return ()
    first = coordinator._tickets[parent]
    require(first.status == A.COMMITTED and first.cert_id.startswith("prerequisite-"), "Invalid prerequisite link")
    return coordinator.wal_store.resource_ids(first.tx_id)


def _blocks_dispatch(c, approval_id):
    tickets = c.list_tickets()
    recovered = {t.tx_id for t in tickets if t.status == A.ROLLED_BACK and t.cert_id.startswith("recovery-")}
    for ticket in tickets:
        if ticket.record_reconciliation.get("prerequisite") != approval_id:
            continue
        if ticket.status in (A.PENDING, A.DISPATCHING):
            return True
        if ticket.status == A.RECOVERY_REQUIRED:
            if not ticket.tx_id or ticket.tx_id not in recovered:
                return True
            tx = c.wal_store.get_transaction(ticket.tx_id)
            if tx.approval_id != ticket.approval_id or tx.status != SagaStatus.ROLLED_BACK:
                return True
    return False


def _certificate(plan, cert):
    require(plan.feasible and plan.status in ("FEASIBLE", "OPTIMAL") and cert.verified and cert.smt_status == "UNSAT"
            and plan.snapshot_id and cert.snapshot_id == plan.snapshot_id and cert.plan_id == plan.plan_id
            and plan.consistency == cert.consistency == "revision_checked" and cert.plan_digest == plan_digest(plan)
            and bool(cert.structured_text) is cert.st_interlocks_proved,
            "A verified revision-checked plan and UNSAT certificate are required")


def _live(c, plan, cert):
    _certificate(plan, cert)
    require(c._sync_graph and plan.plant_namespace == c.plant_namespace and not plan.dispatch_executable
            and plan.pending_external_actions,
            "No verifiable prerequisite work for this station")
    graph = c._sync_graph(None, None)
    check_source_cut(plan, graph, live=True)
    plc = bool(cert.structured_text)
    if plc:
        _control(c, plan, cert, graph)
        control_groups(c.adapters.control, plc_resources(plan, graph))
        check_partial_project(plan, cert, graph, c.adapters.control)
    fresh = (c._verify_live(plan, graph, plc) if c._verify_live is not None else
             verify_plan(plan, graph, max_spindle_temp_c=c.max_spindle_temp_c, include_plc_codegen=plc,
                         live_recheck=True, machine_profile=c.machine_profile))
    _certificate(plan, fresh)
    require(fresh.cert_id == cert.cert_id and fresh.change_digest == cert.change_digest
            and (fresh.structured_text, fresh.st_sha256, fresh.st_proof_model, fresh.standby_resources)
            == (cert.structured_text, cert.st_sha256, cert.st_proof_model, cert.standby_resources),
            "Live prerequisite verification changed")


def _control(c, plan, cert, graph):
    control = getattr(c.adapters, "control", None)
    require(control is not None and not graph.planning.flow, "No supported PLC control port or model")
    if check := getattr(control, "require_dispatchable", None):
        check()
    resources = plc_resources(plan, graph)
    split_plc_programs(cert.structured_text, resources)
    require(resources and all(rid in graph.resources and rid in graph.control and graph.control[rid].program_version
                              and graph.control[rid].program_version == plan.version_tokens.get("control:" + rid)
                              for rid in resources), "Incomplete or stale PLC device revisions")


def _packets(service, plan, cert, nonce):
    packets = service.prepare(plan, cert)
    require(packets, "No authorized prerequisite actions")
    digest = service.readiness(plan.plant_namespace, [p["request"]["target"] for p in packets])
    covered, inventory_done = set(), False
    for i, packet in enumerate(packets):
        body = packet["request"]
        target = body["target"]
        require(target in (WMS, MES) and target in service.ports and not (target == WMS and inventory_done)
                and body["snapshot_id"] == plan.snapshot_id and body["plant_namespace"] == plan.plant_namespace
                and packet["before"] and packet["capability_digest"] == digest, "Unsupported or misordered prerequisite")
        inventory_done |= target == MES
        for key, version in body["expected_revisions"].items():
            require(plan.version_tokens.get(key) == version and (key.startswith("order:") or key not in covered),
                    "Invalid or overlapping object revisions")
            covered.add(key)
        body["idempotency_key"] = sha256_hex(("prerequisite.commit.v1", nonce, i, body))
        packet["source_versions"] = sha256_hex(plan.version_tokens)
    orders, equipment = dispatch_targets(plan)
    return packets, tuple(sorted(covered.union(equipment, ("order:" + oid for oid in orders))))


def _digest(plan, cert, review, packets, resources):
    return sha256_hex(("prepare.v1", plan_digest(plan), cert.cert_id, cert.change_digest, review, packets, resources))


def _linked_digest(first, tx, plan, cert):
    return sha256_hex(("dispatch.v1", first.approval_id, first.change_digest, tx, plan_digest(plan),
                       cert.cert_id, cert.change_digest, plan.snapshot_id))


def _review(plan, cert, packets, owner, retain):
    return dict(plant_namespace=plan.plant_namespace, plan_digest=plan_digest(plan),
                actions=[dict(target=p["request"]["target"], payload=p["request"]["payload"],
                              before_digest=sha256_hex(p["before"]), versions_digest=sha256_hex(p["request"]["expected_revisions"]),
                              intent_digest=sha256_hex(p["request"]["idempotency_key"])) for p in packets],
                owner=owner, retain_until_unix=retain, retention="retain_and_alert", rollback="conditional_reverse",
                orders=dispatch_targets(plan)[0], source_cert_id=cert.cert_id,
                include_plc_codegen=bool(cert.structured_text), source_st_sha256=cert.st_sha256,
                plc_proof_version=cert.st_proof_model.get("version"))


def _free(c, resources):
    for row in c.reconciliation():
        require(row["resource_ids"] and not set(row["resource_ids"]).intersection(resources),
                "Affected objects are quarantined for reconciliation")


def _latest(plan, graph, retain):
    if not plan.wall_clock_bound:
        return retain
    from datetime import datetime
    reference = datetime.fromisoformat(graph.synced_at)
    held = {instance_key(r) for r in graph.executions.values() if r.assignment_locked()}
    starts = [int(parse_instant(op.starts_at, reference).timestamp()) for op in plan.operations
              if instance_key(op) not in held]
    return min([retain, *starts])


class Prerequisites:
    """Injected adapters and fresh-cut planning callbacks. No activation through a planning tool."""

    def __init__(self, prepare, replan, ports, *, capabilities):
        self.prepare, self.replan, self.ports = prepare, replan, ports
        self.capabilities = capabilities

    def readiness(self, plant, targets):
        table = self.capabilities()
        require(isinstance(table, CapabilityTable) and table.plant == plant and table.protocol == "1.1"
                and table.can_execute(targets), "Prerequisite capability unavailable")
        return sha256_hex(table)

    def stage(self, c, plan_id, cert_id, reason, ttl_seconds, *, owner, retain_until_unix):
        require(isinstance(owner, str) and owner.strip() and type(retain_until_unix) is int
                and retain_until_unix > time() + ttl_seconds, "Provide a responsible owner and retention deadline")
        plan, cert = c._plans[plan_id], c._certs[cert_id]
        guard_dispatch(c, plan)
        orders = set(dispatch_targets(plan)[0])
        with c._lock:
            for other in c._tickets.values():
                if other.status == A.DISPATCHING and not other.cert_id.startswith("prerequisite-"):
                    require(orders.isdisjoint(op.order_id for op in other.operations),
                            "An overlapping dispatch decision is already in progress")
        _live(c, plan, cert)
        nonce = "prerequisite-" + uuid4().hex
        packets, resources = _packets(self, plan, cert, nonce)
        _free(c, resources)
        review = _review(plan, cert, packets, owner, retain_until_unix)
        return c._stage(plan_id, nonce, _digest(plan, cert, review, packets, resources), reason, ttl_seconds,
                        plan=plan, record_review=review)

    def _authorized(self, c, ticket, resources, lease):
        review = ticket.record_reconciliation
        plan, cert = c._plans[ticket.plan_id], c._certs[review["source_cert_id"]]
        guard_dispatch(c, plan, exclude=ticket.approval_id)
        _free(c, resources)
        _live(c, plan, cert)
        packets, current = _packets(self, plan, cert, ticket.cert_id)
        require(current == resources and (ticket.snapshot_id, ticket.consistency) == (plan.snapshot_id, plan.consistency)
                and _digest(plan, cert, review, packets, resources) == ticket.change_digest,
                "Prerequisite evidence changed after staging")
        if time() >= min(ticket.expires_at_unix, review["retain_until_unix"]):
            raise ApprovalTokenExpired("Prerequisite decision expired")
        require(c.ring0.verify_and_consume_token(c._tokens[ticket.approval_id], *_token_binding(ticket),
                                                lease_epoch=lease.epoch), "Rejected prerequisite token")
        return packets

    def approve(self, c, ticket, actor, note, on_progress=None):
        plan, cert = c._plans[ticket.plan_id], c._certs[ticket.record_reconciliation["source_cert_id"]]
        try:
            _, resources = _packets(self, plan, cert, ticket.cert_id)
            lease = c.ring0.acquire_leases(ticket.approval_id, resources, 180)
        except Exception:
            return c._finish(ticket, actor, A.ROLLED_BACK, "Prerequisite inputs or leases unavailable")
        try:
            try:
                packets = self._authorized(c, ticket, resources, lease)
            except ApprovalTokenExpired:
                return c._finish(ticket, actor, A.EXPIRED, note, keep_on_error=True)
            except Exception:
                return c._finish(ticket, actor, A.ROLLED_BACK, "Prerequisite evidence or authorization changed")
            accepted = replace(ticket, status=A.DISPATCHING, tx_id="saga-" + ticket.approval_id, decision_note=note)
            with c._lock:
                c._record_ticket(accepted, actor, "approval.dispatching")
                c._tickets[ticket.approval_id] = accepted
            try:
                tx = execute(c.wal_store, accepted, packets, resources, self.ports, on_progress)
                status = A(tx.status.value)
            except Exception:
                status = A.RECOVERY_REQUIRED
            message = note if status == A.COMMITTED else "Prerequisite transaction " + status.value
            return c._finish(accepted, actor, status, message, tx_id=accepted.tx_id, keep_on_error=True)
        finally:
            c.ring0.release_leases(lease.holder_id, lease.epoch)

    def _link(self, c, first, plan, cert):
        _certificate(plan, cert)
        require(bool(cert.structured_text) is first.record_reconciliation.get("include_plc_codegen", False)
                and cert.st_proof_model.get("version") == first.record_reconciliation.get("plc_proof_version"),
                "The linked plan must preserve the prerequisite PLC request")
        require(first in _active(c) and first.status == A.COMMITTED and plan.plant_namespace == c.plant_namespace
                and plan.plan_id != first.plan_id and plan.snapshot_id != first.snapshot_id
                and cert.cert_id != first.record_reconciliation["source_cert_id"] and plan.dispatch_executable is True
                and not plan.pending_external_actions and not plan.assembly_rebindings
                and tuple(first.record_reconciliation["orders"]) == dispatch_targets(plan)[0]
                and time() < first.record_reconciliation["retain_until_unix"],
                "A fresh executable replan covering all prerequisite orders is required")
        guard_dispatch(c, plan, exclude=first.approval_id)
        tx, revisions = recheck(c.wal_store, first, self.ports)
        current = self.readiness(c.plant_namespace, [s.adapter for s in tx.steps])
        require(all(s.receipt.compensation["capability_digest"] == current for s in tx.steps),
                "Prerequisite capabilities changed after commitment")
        exact_claims(plan, tx)
        require(all(plan.version_tokens.get(k) == v for k, v in revisions.items()),
                "Fresh plan does not bind the confirmed prerequisite versions")
        return _linked_digest(first, tx, plan, cert)

    def stage_dispatch(self, c, approval_id, reason, ttl_seconds):
        first = c._tickets[approval_id]
        require(first.status == A.COMMITTED and first in _active(c) and not _blocks_dispatch(c, approval_id),
                "No available prerequisite approval for a new dispatch decision")
        recheck(c.wal_store, first, self.ports)
        plan, cert = self.replan(first)
        digest = self._link(c, first, plan, cert)
        graph = c._check_dispatch(plan, cert)
        if cert.structured_text:
            _control(c, plan, cert, graph)
        c.register_plan(plan)
        c.register_cert(cert)
        latest = _latest(plan, graph, first.record_reconciliation["retain_until_unix"])
        return c._stage(plan.plan_id, cert.cert_id, digest, reason, ttl_seconds, latest_decision=latest, plan=plan,
                        operations=plan.operations, makespan_min=plan.makespan_min,
                        plant_timezone=plan.plant_timezone if not plan.wall_clock_bound else "",
                        structured_text=cert.structured_text, standby_resources=cert.standby_resources,
                        record_review=dict(prerequisite=approval_id))

    def check_link(self, c, ticket, plan, cert):
        first = c._tickets[ticket.record_reconciliation["prerequisite"]]
        require((ticket.structured_text, ticket.standby_resources) == (cert.structured_text, cert.standby_resources),
                "Linked PLC program differs from the reviewed ticket")
        require(ticket.change_digest == self._link(c, first, plan, cert), "The linked decision differs from its evidence")

    def review_recovery(self, c, transaction):
        self.readiness(c.plant_namespace, [step.adapter for step in transaction.steps])
        return review(c.wal_store, transaction, self.ports)

    def recover(self, c, transaction, approval_id, on_progress=None):
        current = review(c.wal_store, transaction, self.ports, approval_id=approval_id)
        claimed = c.wal_store.claim_recovery(current, None, approval_id)
        return compensate(c.wal_store, claimed, self.ports, on_progress, approval_id=approval_id)
