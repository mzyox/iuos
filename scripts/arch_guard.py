"""Check repository source budgets and kernel dependency boundaries."""

import ast
from importlib.util import resolve_name
from pathlib import Path
import sys


KERNEL_PACKAGE = Path("kernel/iuos")
RING0_SOURCE = Path("crates/iuos-ring0/src")
DESKTOP_HOST = Path("desktop/host")
SOURCE_ROOTS = tuple(map(Path, (
    "kernel", "crates", "dsh/plugins", "desktop/ui/src", "desktop/host", "scripts",
    "southbound_kit", "southbound_bridge", "twin_hub", "tests/fakes/automotive_emitter",
)))
SOURCE_SUFFIXES = {".py", ".ts", ".tsx", ".rs", ".cs"}
KIT_ASSET_SUFFIXES = {".js", ".css", ".html"}


def size_checked(path):
    return path.suffix in SOURCE_SUFFIXES or (
        path.parts[0] in {"southbound_kit", "southbound_bridge"} and path.suffix in KIT_ASSET_SUFFIXES
    )

LAYER_DEPENDENCIES = {
    "domain": set(),
    "ports": {"domain"},
    "ring0": {"domain", "ports"},
    "engine": {"domain", "ports", "ring0"},
    "adapters": {"domain", "ports"},
    "app": {"domain", "ports", "ring0", "engine", "adapters"},
}
THIRD_PARTY = {
    "iuos.engine.solver": {"ortools"},
    "iuos.engine.verifier": {"z3"},
    "iuos.engine.st_codegen": {"z3"},
}
SIMULATOR_COMPARISON = 'deployment_mode == "simulator"'
FORBIDDEN_TOKENS = (
    "WO-17", "WO-101", "WO-102", "WO-103", "GEARBOX-HS7", "MS-HOUSING",
    "fixture_F9", "observe_replan_probe", "morning-shift", SIMULATOR_COMPARISON,
)


def repository_paths(root):
    for directory in SOURCE_ROOTS:
        for current, directories, files in (root / directory).walk():
            directories[:] = sorted(set(directories) - {".tmp", "__pycache__"})
            for name in sorted(files):
                path = (current / name).relative_to(root)
                if size_checked(path):
                    yield path
                elif path.suffix != ".pyc" and (
                    path.is_relative_to(KERNEL_PACKAGE) or path.is_relative_to(RING0_SOURCE)
                ):
                    yield path


def check_length(subject, lines, soft_limit, hard_limit, errors, warnings):
    if lines > hard_limit:
        errors.append(f"{subject}: {lines} lines exceed the {hard_limit}-line limit")
    elif lines > soft_limit:
        warnings.append(f"{subject}: {lines} lines exceed the {soft_limit}-line guideline")


def import_targets(node, package):
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]

    target = node.module or ""
    if node.level:
        target = resolve_name("." * node.level + target, package)
    if target == "iuos":
        return [f"{target}.{alias.name}" for alias in node.names]
    return [target]


def import_violation(target, module, layer):
    parts = target.split(".")
    dependency = parts[0]
    if module == "iuos.adapters.southbound_client" and target in {
            "southbound_kit.mock_receiver.validation", "southbound_kit.mock_receiver.physical"}:
        return None
    if module == "iuos.app.twin_api" and target == "twin_hub.gateway":
        return None
    if module == "iuos.app.what_if_api" and target in {"twin_hub.gateway", "twin_hub.simulation"}:
        return None
    if dependency == "tests":
        return f"production code cannot import {target}"
    if dependency == "iuos":
        if len(parts) > 1:
            target_layer = parts[1]
            if target_layer != layer and target_layer not in LAYER_DEPENDENCIES.get(layer, ()):
                return f"{layer or 'iuos package root'} cannot import {target}"
    elif dependency not in sys.stdlib_module_names and dependency not in THIRD_PARTY.get(module, ()):
        return f"{module} cannot import third-party dependency {target}"
    return None


def check_imports(path, node, errors):
    parts = path.relative_to(KERNEL_PACKAGE).with_suffix("").parts
    layer = parts[0] if len(parts) > 1 else None
    package = ".".join(("iuos", *parts[:-1]))
    module = package if parts[-1] == "__init__" else f"{package}.{parts[-1]}"
    location = f"{path.as_posix()}:{node.lineno}"
    try:
        targets = import_targets(node, package)
    except ImportError:
        errors.append(f"{location}: relative import exceeds the iuos package boundary")
        return
    for target in targets:
        violation = import_violation(target, module, layer)
        if violation:
            errors.append(f"{location}: {violation}")


def southbound_target(path, target, relative, line, errors):
    kit = path.parts[0] == "southbound_kit"
    name = target.partition(".")[0]
    if path.parts[0] == "twin_hub":
        if (name in sys.stdlib_module_names or name == "twin_hub" or target in {
                "southbound_kit.mock_receiver.validation", "southbound_kit.mock_receiver.topology",
                "southbound_kit.mock_receiver.wire", "southbound_kit.mock_receiver.events"}):
            return
        errors.append(f"{path.as_posix()}:{line}: twin_hub cannot import {target}")
        return
    if kit and relative and (target == "southbound_kit.mock_receiver" or target.startswith("southbound_kit.mock_receiver.")):
        return
    if name not in sys.stdlib_module_names and (kit or name not in {"iuos", "southbound_bridge", "southbound_kit"}):
        errors.append(f"{path.as_posix()}:{line}: {path.parts[0]} cannot import {target}")


def check_southbound_imports(path, node, errors):
    package = ".".join(path.parts[:-1])
    try:
        targets = import_targets(node, package)
    except ImportError:
        errors.append(f"{path.as_posix()}:{node.lineno}: relative import escapes {path.parts[0]}")
        return
    for target in targets:
        southbound_target(path, target, isinstance(node, ast.ImportFrom) and node.level, node.lineno, errors)


def check_kit_dynamic_imports(path, tree, errors):
    modules, loaders = {"importlib", "builtins"}, {"__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(a.asname or a.name for a in node.names if a.name in {"importlib", "builtins"})
        if isinstance(node, ast.ImportFrom) and node.module in {"importlib", "builtins"} and not node.level:
            loaders.update(a.asname or a.name for a in node.names if a.name in {"import_module", "__import__"})
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        direct = isinstance(func, ast.Name) and func.id in loaders
        member = (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                  and func.value.id in modules and func.attr in {"import_module", "__import__"})
        if direct or member:
            arg = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "name"), None)
            if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
                errors.append(f"{path.as_posix()}:{node.lineno}: cannot verify dynamic kit dependency")
            else:
                southbound_target(path, arg.value, False, node.lineno, errors)


def is_simulator_comparison(node):
    operands = (node.left, *node.comparators)
    for operator, left, right in zip(node.ops, operands, node.comparators):
        if not isinstance(operator, ast.Eq):
            continue
        for mode, value in ((left, right), (right, left)):
            if not isinstance(value, ast.Constant) or value.value != "simulator":
                continue
            match mode:
                case ast.Name(id="deployment_mode") | ast.Attribute(attr="deployment_mode"):
                    return True
                case ast.Subscript(slice=ast.Constant(value="deployment_mode")):
                    return True
    return False


def check_python(path, source, errors, warnings):
    filename = path.as_posix()
    try:
        tree = ast.parse(source, filename=filename)
    except (SyntaxError, UnicodeError) as exc:
        errors.append(f"{filename}: cannot parse Python source ({exc})")
        return

    in_kernel = path.is_relative_to(KERNEL_PACKAGE)
    if path.parts[0] in {"southbound_kit", "twin_hub"}:
        check_kit_dynamic_imports(path, tree, errors)
    check_simulator = in_kernel and SIMULATOR_COMPARISON.encode() not in source
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lines = node.end_lineno - node.lineno + 1
            subject = f"{filename}:{node.lineno}: function {node.name}"
            check_length(subject, lines, 70, 90, errors, warnings)
        elif in_kernel and isinstance(node, (ast.Import, ast.ImportFrom)):
            check_imports(path, node, errors)
        elif path.parts[0] in {"southbound_kit", "southbound_bridge", "twin_hub"} and isinstance(node, (ast.Import, ast.ImportFrom)):
            check_southbound_imports(path, node, errors)
        elif check_simulator and isinstance(node, ast.Compare) and is_simulator_comparison(node):
            errors.append(f"{filename}:{node.lineno}: forbidden simulator deployment comparison")


def check_repository(root: Path) -> tuple[list[str], list[str]]:
    """Return architecture violations and soft-limit warnings for a repository."""
    errors, warnings = [], []
    rust_lines = host_lines = 0
    for path in repository_paths(root):
        filename = path.as_posix()
        try:
            source = (root / path).read_bytes()
        except OSError as exc:
            errors.append(f"{filename}: cannot read source ({exc})")
            continue

        if size_checked(path):
            lines = len(source.splitlines())
            check_length(filename, lines, 350, 400, errors, warnings)
            if path.suffix == ".rs" and path.is_relative_to(RING0_SOURCE):
                rust_lines += lines
            if path.suffix == ".cs" and path.is_relative_to(DESKTOP_HOST):
                host_lines += lines

        if path.is_relative_to(KERNEL_PACKAGE) or path.is_relative_to(RING0_SOURCE):
            for token in FORBIDDEN_TOKENS:
                if token.encode() in source:
                    errors.append(f"{filename}: forbidden scenario token {token!r}")

        if path.suffix == ".py" and path.parts[0] in ("kernel", "scripts", "southbound_kit", "southbound_bridge", "tests", "twin_hub"):
            check_python(path, source, errors, warnings)

    if rust_lines > 1200:
        errors.append(f"{RING0_SOURCE.as_posix()}: {rust_lines} total Rust lines exceed the 1200-line budget")
    if host_lines > 350:
        errors.append(f"{DESKTOP_HOST.as_posix()}: {host_lines} total C# lines exceed the 350-line budget")
    return errors, warnings


def main() -> int:
    errors, warnings = check_repository(Path(__file__).resolve().parents[1])
    for warning in warnings:
        print(f"WARNING: {warning}")
    for error in errors:
        print(f"ERROR: {error}")
    if errors:
        print(f"Architecture guard failed ({len(errors)} errors, {len(warnings)} warnings).")
        return 1
    print(f"Architecture guard passed ({len(warnings)} warnings).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
