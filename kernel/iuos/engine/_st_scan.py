"""Parse only the exact executable scan subset. No unconsumed source lines are allowed."""

from operator import eq, ge, gt, le, lt, ne
import re

from iuos.domain import sha256_hex
from .st_machine import COMMANDS, FLAGS, TIMERS, WORDS


_COMPARE = {"=": eq, "<>": ne, "<": lt, "<=": le, ">": gt, ">=": ge}


def _atom(item, flags, words):
    if item in ("TRUE", "FALSE"):
        return ("literal", item == "TRUE")
    if item in flags:
        return ("symbol", item)
    if item.startswith("NOT ") and item[4:] in flags:
        return ("not", item[4:])
    match = re.fullmatch(r"\(([A-Za-z]+) (<=|>=|<>|=|<|>) ([A-Za-z]+|0|[1-9][0-9]{0,4})\)", item)
    if match:
        left, comparator, right = match.groups()
        if left in words and right in words and words[left] == words[right]:
            return ("compare", comparator, left, right)
        if left in words and right.isdigit() and int(right) <= (32767 if words[left] == "INT" else 65535):
            return ("compare", comparator, left, int(right))
    raise ValueError("Unsupported or ill-typed scan expression")


def _parse(expr, flags, words):
    return tuple(tuple(_atom(t, flags, words) for t in clause.split(" AND ")) for clause in expr.split(" OR "))


def _eval(atom, values, ops):
    match atom:
        case ("literal", value):
            return value
        case ("symbol", name):
            return values[name]
        case ("not", name):
            return ops.Not(values[name])
        case ("compare", op, left, right):
            return _COMPARE[op](values[left], right if type(right) is int else values[right])


def expression(ast, values, ops):
    return ops.Or(*(ops.And(*(_eval(term, values, ops) for term in clause)) for clause in ast))


class _Source:
    def __init__(self, source):
        if not isinstance(source, str) or len(source) > 16384 or not source.isascii() or "\r" in source:
            raise ValueError("Expected a finite ASCII scan program with LF separators")
        self.lines = iter(source.split("\n"))
        self.flags = set(FLAGS) | {"Previous"}
        self.words = dict(WORDS, Phase="UINT")

    def expect(self, line):
        if next(self.lines, None) != line:
            raise ValueError("Unexpected or incomplete scan statement")

    def take(self, regex):
        result = re.fullmatch(regex, next(self.lines, ""))
        if not result:
            raise ValueError("Unsupported scan syntax")
        return result[1]

    def assignment(self, name):
        expr = self.take(name + r" := (.+);")
        ast = _parse(expr, self.flags, self.words)
        self.flags.add(name)
        return ast

    def declarations(self, spec):
        self.expect("PROGRAM IUOS_" + sha256_hex(spec["resource_id"])[:24])
        self.expect("VAR")
        for n in (*FLAGS, *WORDS):
            self.expect(f"    {n} AT {spec['inputs'][n]['source']} : {WORDS.get(n, 'BOOL')};")
        for n in COMMANDS:
            self.expect(f"    {n} AT {spec['outputs'][n]} : BOOL;")
        for n, value in (("Phase", "UINT := 0"), ("Previous", "BOOL := TRUE"), ("Demand", "BOOL := FALSE"),
                         ("Allowed", "BOOL := FALSE")):
            self.expect(f"    {n} : {value};")
        for n in TIMERS:
            for field in ("In", "Prev", "Q"):
                self.expect(f"    {n}{field} : BOOL := FALSE;")
            self.expect(f"    {n}ET : UINT := 0;")
        self.expect("END_VAR")
        self.expect("VAR CONSTANT")
        pts = {}
        for n in TIMERS:
            pt = int(self.take(f"    {n}PT : UINT := ([1-9][0-9]{{0,3}});"))
            if pt % 20 or pt > 1200:
                raise ValueError("Preset outside the rounded scan profile")
            pts[n+"PT"] = pt
        self.expect("END_VAR")
        return pts

    def timer(self, n):
        enable = self.assignment(n+"In")
        self.expect(f"IF NOT {n}In THEN")
        self.expect(f"    {n}ET := 0;")
        self.expect(f"ELSIF {n}Prev AND ({n}ET < {n}PT) THEN")
        self.expect(f"    {n}ET := {n}ET + 20;")
        self.expect("END_IF;")
        self.expect(f"{n}Prev := {n}In;")
        self.words.update({n+"ET": "UINT", n+"PT": "UINT"})
        return enable, self.assignment(n+"Q")


def parse(source, spec):
    code = _Source(source)
    program = code.declarations(spec)
    for name in ("Allowed", "Demand"):
        program[name] = code.assignment(name)
    for n in TIMERS:
        program[n] = code.timer(n)
    branches = []
    for i in range(5):
        condition = code.take(("IF" if i == 0 else "ELSIF") + r" (.+) THEN")
        destination = int(code.take(r"    Phase := ([0-3]);"))
        branches.append((_parse(condition, code.flags, code.words), destination))
    program["branches"] = branches
    code.expect("END_IF;")
    program["Previous"] = code.assignment("Previous")
    for name in COMMANDS:
        program[name] = code.assignment(name)
    code.expect("END_PROGRAM")
    code.expect("")
    if next(code.lines, None) is not None:
        raise ValueError("Extra code follows the verified program")
    return program


def initial():
    return {"Phase": 0, "Previous": True, **{n+"Prev": False for n in TIMERS}, **{n+"ET": 0 for n in TIMERS}}


def scan(program, old, inputs, ops):
    values = {**old, **inputs}
    for name in ("Allowed", "Demand"):
        values[name] = expression(program[name], values, ops)
    for n in TIMERS:
        enable, done = program[n]
        on = values[n+"In"] = expression(enable, values, ops)
        et, pt = old[n+"ET"], program[n+"PT"]
        values[n+"PT"] = pt
        values[n+"ET"] = ops.If(on, ops.If(ops.And(old[n+"Prev"], et < pt), et+20, et), 0)
        values[n+"Prev"] = on
        values[n+"Q"] = expression(done, values, ops)
    phase = old["Phase"]
    for condition, target in reversed(program["branches"]):
        phase = ops.If(expression(condition, values, ops), target, phase)
    values["Phase"] = phase
    for name in ("Previous", *COMMANDS):
        values[name] = expression(program[name], values, ops)
    return values
