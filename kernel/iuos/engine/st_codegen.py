"""Generate IEC 61131-3 programs and prove their StartCycle assignments safe."""

from hashlib import sha256
from math import isfinite
import re

import z3

from iuos.domain import CandidatePlan, ResourceDimension, SemanticGraph, canonical_json, sha256_hex
from iuos.domain.instances import instance_key
from ._job_progress import completed_keys


_INTERLOCKS = ("MachineReady", "SafetyInterlockOk", "EmergencyStopN")


def st_proof_model():
    """Describe what the guard refutation consumes and what it can establish."""
    return {
        "inputs": list(_INTERLOCKS),
        "assumptions": "Each scan supplies truthful Boolean inputs for readiness, interlock clearance "
                       "and emergency stop released. Their physical wiring and freshness are external assumptions.",
        "subset": "Generated PROGRAM with BOOL inputs, optional parameter constants and a single IF/ELSE "
                  "assigning StartCycle in both branches. Guards use Boolean inputs, literals, NOT, AND, XOR or OR.",
        "invariant": "StartCycle implies MachineReady AND SafetyInterlockOk AND EmergencyStopN",
        "standby_invariant": "StartCycle = FALSE for every input valuation",
        "scope": "UNSAT excludes counterexamples in this model. Sensor integrity, compiled code, scan timing "
                 "and physical machine safety are outside the proof.",
    }


_INPUTS = "\n".join(f"    {name} : BOOL;" for name in _INTERLOCKS)
_PROLOGUE = f"VAR_INPUT\n{_INPUTS}\nEND_VAR\nVAR_OUTPUT\n    StartCycle : BOOL;\nEND_VAR"
_TOKEN = re.compile(r"[A-Z_][A-Z0-9_]*|[()]", re.ASCII | re.IGNORECASE)
_PRECEDENCE = {"OR": 1, "XOR": 2, "AND": 3}
_STRING = r"'(?:[^'$\r\n]|\$[0-9A-F]{2})*'"
_NUMBER = r"-?\d+(?:\.\d+)?(?:E[+-]?\d+)?"
_CONSTANT = rf"Op\d+_\w+\s*:\s*(?:BOOL|LINT|LREAL|STRING)\s*:=\s*(?:TRUE|FALSE|{_NUMBER}|{_STRING})\s*;"
_STATEMENT = (r"IF\s+(?P<guard>.*?)\s+THEN\s+StartCycle\s*:=\s*(?P<yes>TRUE|FALSE)\s*;\s*"
              r"ELSE\s+StartCycle\s*:=\s*(?P<no>TRUE|FALSE)\s*;\s*END_IF\s*;")
_PROGRAM = (r"PROGRAM\s+\w+\s+" + r"\s*".join(re.escape(line.strip()) for line in _PROLOGUE.splitlines())
            + rf"\s*(?:VAR\s+CONSTANT\s+(?:{_CONSTANT}\s*)+END_VAR\s+)?"
            + _STATEMENT + r"\s+END_PROGRAM")


def _program_name(resource_id):
    return "IUOS_" + sha256_hex(resource_id)[:24]


def _literal(value):
    if isinstance(value, bool):
        return "BOOL", "TRUE" if value else "FALSE"
    if isinstance(value, int) and -(2**63) <= value < 2**63:
        return "LINT", str(value)
    if isinstance(value, float) and isfinite(value):
        return "LREAL", repr(value).upper()
    value = value if isinstance(value, str) else canonical_json(value)
    encoded = "".join(chr(byte) if 32 <= byte < 127 and byte not in (36, 39) else f"${byte:02X}"
                      for byte in value.encode("utf-8"))
    return "STRING", f"'{encoded}'"


def control_operations(plan, graph):
    """Only unfinished MES operations may request a new cycle."""
    completed = completed_keys(graph)
    from iuos.domain.unit_isolation import isolated_work
    isolated = isolated_work(graph)
    return tuple(op for op in plan.operations if instance_key(op) not in completed and not isolated(op))


def _parameters(operations, graph):
    declarations = []
    for index, operation in enumerate(operations, 1):
        process = graph.processes[graph.orders[operation.order_id].process_key]
        matches = [spec for spec in process.operations if spec.operation_instance_id == operation.operation_instance_id]
        if not matches:
            base = operation.operation_id.removesuffix("/" + operation.unit_id) if operation.unit_id else operation.operation_id
            matches = [s for s in process.operations if s.operation_id == base and s.visit_index == operation.visit_index]
        if len(matches) != 1:
            raise ValueError(f"No unique process parameters for {operation.operation_instance_id}")
        spec, = matches
        parameters = {**process.parameters, **spec.parameters}
        names = set()
        for key, value in sorted(parameters.items()):
            suffix = re.sub(r"[^a-zA-Z0-9]+", "_", key).strip("_") or "Parameter"
            name = f"Op{index}_{suffix}"
            while name.upper() in names:
                name += "_2"
            names.add(name.upper())
            kind, literal = _literal(value)
            declarations.append(f"    {name} : {kind} := {literal};")
    return ["VAR CONSTANT", *declarations, "END_VAR"] if declarations else []


def generate_structured_text(plan: CandidatePlan, graph: SemanticGraph, resource_id: str) -> tuple[str, str]:
    operations = [op for op in control_operations(plan, graph) if resource_id in op.resource_ids]
    enabled = bool(operations) and graph.resources[resource_id].is_available()
    program = "\n".join((
        f"PROGRAM {_program_name(resource_id)}", _PROLOGUE, *_parameters(operations, graph), "",
        "IF " + " AND ".join(_INTERLOCKS) + " THEN", f"    StartCycle := {'TRUE' if enabled else 'FALSE'};", "ELSE",
        "    StartCycle := FALSE;", "END_IF;", "END_PROGRAM", "",
    ))
    return program, sha256(program.encode("utf-8")).hexdigest()


def plc_resources(plan, graph):
    from iuos.domain.unit_isolation import isolated_work
    isolated = isolated_work(graph)
    assigned = {rid for op in plan.operations if not isolated(op) for rid in op.resource_ids
                if graph.resources[rid].dimension == ResourceDimension.EQUIPMENT}
    project = set(assigned)
    for rid in assigned.intersection(graph.control):
        project.update(graph.control[rid].project_resources)
    return tuple(sorted(project))


def split_plc_programs(source, resource_ids):
    """Resolve the certificate's IEC program blocks to their approved resources."""
    blocks = re.findall(r"(?ms)^PROGRAM .*?^END_PROGRAM[ \t]*\r?\n", source)
    if len(blocks) != len(resource_ids) or "".join(blocks) != source:
        raise ValueError("Certificate PLC programs do not cover the assigned equipment")
    for resource_id, block in zip(resource_ids, blocks, strict=True):
        if block.splitlines()[0] != f"PROGRAM {_program_name(resource_id)}":
            raise ValueError(f"Certificate PLC program does not match {resource_id}")
    return tuple(zip(resource_ids, blocks, strict=True))


def is_unmapped_project(source, resources):
    """Accept an idle local BOOL or complete IUOS programs with no external I/O."""
    if re.fullmatch(r"\s*PROGRAM\s+\w+\s+VAR\s+(\w+)\s*:\s*BOOL\s*;\s*END_VAR\s+"
                    r"\1\s*:=\s*(?:TRUE|FALSE)\s*;\s*END_PROGRAM\s*", source, re.I | re.ASCII):
        return True
    names = set(_program_name(rid) for rid in resources)
    blocks = re.findall(r"(?ms)^PROGRAM (\w+)\b.*?^END_PROGRAM[ \t]*\r?\n", source)
    supplied = [rid for rid in resources if _program_name(rid) in blocks]
    if not blocks or len(set(blocks)) != len(blocks) or not set(blocks).issubset(names):
        return False
    try:
        programs = split_plc_programs(source, sorted(supplied))
    except ValueError:
        return False
    return all(prove_st_interlocks(program)[0] for _, program in programs)


class _GuardParser:
    def __init__(self, source):
        self.tokens = _TOKEN.findall(source.upper())
        if "".join(self.tokens) != re.sub(r"\s+", "", source.upper()):
            raise ValueError("Invalid character in ST guard")
        self.index = 0

    def peek(self):
        return self.tokens[self.index] if self.index < len(self.tokens) else ""

    def take(self):
        token = self.peek()
        self.index += 1
        return token

    def expression(self, minimum=1):
        token = self.take()
        if token == "NOT":
            node = ("NOT", self.expression(4))
        elif token == "(":
            node = self.expression()
            if self.take() != ")":
                raise ValueError("Unbalanced parentheses in ST guard")
        elif token and token not in _PRECEDENCE and token != ")":
            node = ("VALUE", token)
        else:
            raise ValueError("Expected a boolean operand in ST guard")
        while (priority := _PRECEDENCE.get(self.peek(), 0)) >= minimum:
            operator = self.take()
            node = (operator, node, self.expression(priority + 1))
        return node


def _to_z3(node, symbols):
    operator, *operands = node
    if operator == "VALUE":
        name, = operands
        if name in ("TRUE", "FALSE"):
            return z3.BoolVal(name == "TRUE")
        if name not in symbols:
            raise ValueError(f"Undeclared ST input {name}")
        return symbols[name]
    functions = {"AND": z3.And, "OR": z3.Or, "XOR": z3.Xor, "NOT": z3.Not}
    return functions[operator](*(_to_z3(operand, symbols) for operand in operands))


def prove_st_interlocks(st_source: str, *, require_stopped=False) -> tuple[bool, dict | None]:
    """Check the supported ST subset, including both branches and the sole output assignment."""
    source = st_source.strip()
    # Match the whole body so an additional assignment cannot invalidate the proof.
    statement = re.fullmatch(_PROGRAM if source.upper().startswith("PROGRAM ") else _STATEMENT,
                             source, re.IGNORECASE | re.DOTALL | re.ASCII)
    if not statement:
        return False, {"reason": "Unsupported ST program or StartCycle assignment"}
    try:
        parser = _GuardParser(statement["guard"])
        tree = parser.expression()
        if parser.peek():
            raise ValueError("Unexpected token in ST guard")
        symbols = {name.upper(): z3.Bool(name) for name in _INTERLOCKS}
        safe = z3.And(*(symbols[name.upper()] for name in _INTERLOCKS))
        condition = _to_z3(tree, symbols)
    except (ValueError, RecursionError) as exc:
        return False, {"reason": str(exc)}
    start = z3.Bool("StartCycle")
    solver = z3.Solver()
    solver.add(start == z3.If(condition, statement["yes"].upper() == "TRUE", statement["no"].upper() == "TRUE"))
    solver.add(start)
    if not require_stopped:
        solver.add(z3.Not(safe))
    result = solver.check()
    if result == z3.unsat:
        return True, None
    if result != z3.sat:
        return False, {"reason": solver.reason_unknown()}
    model = solver.model()
    return False, {str(symbol): z3.is_true(model.eval(symbol, model_completion=True))
                   for symbol in (start, *symbols.values())}
