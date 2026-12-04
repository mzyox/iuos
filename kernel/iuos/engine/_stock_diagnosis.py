"""Material-only snapshot diagnoses respect the scope of physical unit admission."""

from dataclasses import replace

from ._flow_isolation import Isolation
from ._flow_material import diagnose_material_shortages
from ._job_inventory import job_shortages
from ._job_isolation import job_graph
from ._job_selection import _variants


def diagnose_snapshot(graph, horizon):
    if "intermediate_material_issue" in graph.unsupported_constraints:
        return []
    flow = graph.planning.flow
    if flow is None:
        if not graph.planning.time_phased_materials.requirements:
            return []
        choices = iter(_variants(graph, graph.orders))
        choice = next(choices)
        if next(choices, None) is not None:
            # Omit demand from orders with ambiguous unit admission. A deficit in the
            # remaining orders alone is a sufficient shortage across every branch.
            stock = graph.planning.time_phased_materials
            stock = replace(stock, requirements=tuple(d for d in stock.requirements if d.order_id not in choice))
            graph = replace(graph, planning=replace(graph.planning, time_phased_materials=stock))
        return job_shortages(job_graph(graph, choice), horizon)
    if not flow.time_phased_materials:
        return []
    scene = flow.to_model()
    policy = Isolation(scene, graph.executions.values())
    executions = policy.executions
    if policy.excluded:
        choices = iter(policy.selections())
        chosen = next(choices)
        if next(choices, None) is not None:
            fixed = {oid for oid, ids in policy.pool.items() if len(ids) <= policy.required[oid]}
            # Removing every contingent claimant gives an optimistic stock envelope.
            chosen = {uid for uid in chosen if policy.units[uid]["order"] in fixed}
            executions = [row for row in executions if row.order_id in fixed]
        scene = policy.project(chosen)
    return diagnose_material_shortages(scene, horizon, executions=executions)
