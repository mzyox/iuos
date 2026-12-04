"""Prove the whole project, then bind its exact packaging evidence to the certificate."""
from hashlib import sha256
import re

from iuos.domain.instances import instance_key
from .graph_sync import latest_telemetry
from .st_codegen import split_plc_programs
from .st_machine import generate_machine, prove_machine, validate_group


def _build(source, resources, expected, attest):
    proof = attest(source, resources, expected)
    if (proof["compiler"] != "STruC++" or proof["version"] != "0.7.0" or proof["scan_ms"] != 20
            or proof["st_sha256"] != sha256(source.encode()).hexdigest()
            or not all(re.fullmatch("[a-f0-9]{64}", proof[k]) for k in
                       ("package_sha256", "config_sha256", "toolchain_sha256"))):
        raise ValueError("Unrecognized build manifest")
    return proof


def _busy(graph, plan, resources):
    members = set(resources)
    latest = latest_telemetry(graph.telemetry)
    for rid in members:
        if (graph.resources[rid].state == "running" or graph.native_resource_states.get(rid) == "running"
                or rid in latest and latest[rid].state == "running"):
            return True
    assigned = {instance_key(op) for op in (*graph.schedules.values(), *plan.operations)
                if members.intersection(op.resource_ids)}
    return any(row.state == "running" and (row.resource_id in members or instance_key(row) in assigned)
               for row in (*graph.executions.values(), *graph.shared_executions))


def machine_certificate(z3, certify, plan, graph, resources, standby, limit, materials, profile):
    try:
        specs, attest = profile
        specs = validate_group(specs)
        if tuple(s["resource_id"] for s in specs) != tuple(resources):
            raise ValueError("Incomplete controller scope")
        if any(s["max_temp_deci_c"] > limit * 10 for s in specs):
            raise ValueError("Control threshold exceeds the plant limit")
        if _busy(graph, plan, resources):
            raise ValueError("Cannot replace a controller during active work")
        source = "".join(generate_machine(s, standby=s["resource_id"] in standby) for s in specs)
        programs = []
        for (rid, block), spec in zip(split_plc_programs(source, resources), specs, strict=True):
            report = prove_machine(z3, block, spec, standby=rid in standby)
            if not report["verified"] or report["status"] != "UNSAT":
                return certify(plan, graph, "ST_UNSAFE", counterexample=dict(resource_id=rid, proof=report))
            programs.append(report)
        expected = {plan.version_tokens["control:" + rid] for rid in resources}
        if len(expected) != 1:
            raise ValueError("Controller members have different versions")
        build = _build(source, resources, expected.pop(), attest)
        evidence = dict(version="iuos.st.bmc.v1", programs=programs, specs=specs, build=build)
        return certify(plan, graph, "UNSAT", source=source, standby=standby, materials=materials, machine=evidence)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OSError, RuntimeError):
        return certify(plan, graph, "ST_UNAVAILABLE", counterexample={"reason": "Unverified controller scope or package"})
