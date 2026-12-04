"""Reconcile durable workstation receipts left by installations predating ERPNext reporting."""

from iuos.domain import ExecutionRecord


def reconcile_executions(runtime):
    history = runtime.coordinator.history
    pending = history.pending_executions()
    if not pending:
        return
    rows = {row.execution_id: row for row in runtime.adapters.execution.read_executions()}
    for key, actor, action, payload in pending:
        if rows.get(key) == ExecutionRecord(**payload["after"]):
            history.finish_execution(runtime.ring0, actor, action, key, payload)
            runtime.events.publish(action, {"execution_id": key})
        elif rows.get(key) == ExecutionRecord(**payload["before"]):
            history.discard_intent(key)
        else:
            history.finish_execution(runtime.ring0, actor, "execution.reconciliation_required", key,
                                     {**payload, "requested_event": action, "observed": rows.get(key)})
            runtime.events.publish("execution.reconciliation_required", {"execution_id": key})
