"""The new exhaustive witnesses have no local dependencies beyond empty package initializers."""
import ast
from pathlib import Path
import sys
from unittest import TestCase


class IndependentOracles(TestCase):
    def test_no_solver_adapter_or_projection_is_reachable_through_a_local_import(self):
        tests = Path(__file__).resolve().parents[1]
        folder = tests / "helpers"
        paths = [folder / f"{name}.py" for name in (
            "slot_oracle", "oracle_discrete", "oracle_batch", "oracle_hybrid", "oracle_prescription")]
        for path in (tests/"__init__.py", folder/"__init__.py", *paths):
            with self.subTest(helper=path.name):
                self.check_source(path.read_text(encoding="utf8"))

    def check_source(self, source):
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                self.assertFalse(node.level)
                names = [node.module]
            elif isinstance(node, ast.Import):
                names = [item.name for item in node.names]
            else:
                if isinstance(node, (ast.Name, ast.Attribute)):
                    name = node.id if isinstance(node, ast.Name) else node.attr
                    self.assertNotIn(name, {"__import__", "exec", "eval", "import_module"})
                continue
            for name in names:
                root = name.split(".")[0]
                self.assertIn(root, sys.stdlib_module_names)
                self.assertNotIn(root, {"importlib", "runpy", "sys", "ctypes", "subprocess"})

    def test_indirect_model_use_fails_the_guard(self):
        for statement in ("from .oracle_shared import objective", "import iuos", "from importlib import import_module",
                          "import tests.helpers.oracle_model", "import ortools", "__import__('z3')"):
            with self.subTest(statement=statement), self.assertRaises(AssertionError):
                self.check_source(statement)
