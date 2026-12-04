"""Exercise architecture violations using isolated repository fixtures."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.arch_guard import check_repository


REPO_ROOT = Path(__file__).resolve().parents[2]


class ArchGuardTests(unittest.TestCase):
    def setUp(self):
        temp_root = REPO_ROOT / ".tmp"
        temp_root.mkdir(exist_ok=True)
        fixture = TemporaryDirectory(prefix="arch-guard-", dir=temp_root)
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)

    def write_source(self, filename, source):
        path = self.root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")

    def assert_rejected(self, message):
        errors, warnings = check_repository(self.root)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn(message, errors[0])
        self.assertEqual(warnings, [])

    def test_repository_is_clean(self):
        self.assertEqual(check_repository(REPO_ROOT), ([], []))

    def test_source_file_length(self):
        paths = (
            "kernel/iuos/domain/model.py", "crates/another-crate/src/lib.rs",
            "dsh/plugins/example.ts", "desktop/ui/src/example.tsx",
            "desktop/host/Example.cs", "scripts/example.py",
            "southbound_kit/mock_receiver/http.py", "southbound_kit/mock_receiver/ui.js", "southbound_bridge/http.py", "twin_hub/gateway/http.py",
        )
        for path in paths:
            with self.subTest(path=path):
                comment = "#\n" if path.endswith(".py") else "//\n"
                self.write_source(path, comment * 401)
                errors, warnings = check_repository(self.root)
                self.assertIn(f"{path}: 401 lines exceed the 400-line limit", errors)
                self.assertEqual(warnings, [])
                (self.root / path).unlink()

    def test_source_file_warning_thresholds(self):
        for lines, warning_count in ((350, 0), (351, 1), (400, 1)):
            with self.subTest(lines=lines):
                self.write_source("scripts/example.py", "#\n" * lines)
                errors, warnings = check_repository(self.root)
                self.assertEqual(errors, [])
                self.assertEqual(len(warnings), warning_count, warnings)

    def test_python_function_length(self):
        cases = (
            ("kernel/iuos/domain/model.py", "def oversized():\n", "    pass\n"),
            ("scripts/example.py", "class Example:\n    async def oversized(self):\n", "        pass\n"),
            ("southbound_kit/mock_receiver/api.py", "def oversized():\n", "    pass\n"),
            ("southbound_bridge/server.py", "def oversized():\n", "    pass\n"),
        )
        for path, header, body in cases:
            with self.subTest(path=path):
                self.write_source(path, header + "\n" * 89 + body)
                self.assert_rejected("function oversized: 91 lines exceed the 90-line limit")
                (self.root / path).unlink()

    def test_python_function_warning_thresholds(self):
        for lines, warning_count in ((70, 0), (71, 1), (90, 1)):
            with self.subTest(lines=lines):
                self.write_source("scripts/example.py", "def example():\n" + "\n" * (lines - 2) + "    pass\n")
                errors, warnings = check_repository(self.root)
                self.assertEqual(errors, [])
                self.assertEqual(len(warnings), warning_count, warnings)

    def test_engine_cannot_import_adapters(self):
        cases = (
            "import iuos.adapters.industrial as industrial\n",
            "from iuos import domain, adapters\n",
            "from ... import adapters\n",
            "from ...adapters import industrial\n",
        )
        for source in cases:
            with self.subTest(source=source):
                self.write_source("kernel/iuos/engine/nested/planner.py", source)
                self.assert_rejected("engine cannot import iuos.adapters")

    def test_kit_is_independently_importable(self):
        path = "southbound_kit/mock_receiver/example.py"
        for statement in ("import iuos", "from iuos.adapters import native", "import requests",
                          "from southbound_bridge import server", "from ... import kernel",
                          "from importlib import import_module as load\nload('iuos.adapters')",
                          "__import__('requests')", "import importlib\nimportlib.import_module(unknown)"):
            with self.subTest(statement=statement):
                self.write_source(path, statement)
                errors, _ = check_repository(self.root)
                self.assertEqual(len(errors), 1, errors)
        self.write_source(path, "from . import server\nimport http.server\nimport sqlite3")
        self.assertEqual(check_repository(self.root), ([], []))

    def test_bridge_cannot_ship_test_fakes(self):
        self.write_source("southbound_bridge/server.py", "from tests.fakes import industrial")
        self.assert_rejected("southbound_bridge cannot import tests.fakes")

    def test_twin_is_limited_to_the_protocol_and_standard_library(self):
        path = "twin_hub/replay/core.py"
        for target in ("tests.fakes", "requests", "iuos.engine", "southbound_bridge.writes",
                       "southbound_kit.mock_receiver.runner"):
            with self.subTest(target=target):
                self.write_source(path, f"import {target}")
                self.assert_rejected("twin_hub cannot import " + target)
        self.write_source(path, "from southbound_kit.mock_receiver.validation import validate")
        self.assertEqual(check_repository(self.root), ([], []))

    def test_domain_cannot_import_engine(self):
        self.write_source("kernel/iuos/domain/model.py", "from .. import engine\n")
        self.assert_rejected("domain cannot import iuos.engine")

    def test_adapters_cannot_import_ortools(self):
        self.write_source("kernel/iuos/adapters/schedule.py", "from ortools.sat import python\n")
        self.assert_rejected("iuos.adapters.schedule cannot import third-party dependency ortools.sat")

    def test_solver_dependencies_are_limited_to_their_modules(self):
        cases = (("workflow", "ortools"), ("workflow", "z3"), ("solver", "z3"), ("verifier", "ortools"))
        for module, dependency in cases:
            with self.subTest(module=module, dependency=dependency):
                path = f"kernel/iuos/engine/{module}.py"
                self.write_source(path, f"import {dependency}\n")
                self.assert_rejected(f"iuos.engine.{module} cannot import third-party dependency {dependency}")
                (self.root / path).unlink()

    def test_kernel_cannot_import_test_fakes(self):
        for source in ("import tests.fakes\n", "from tests import fakes\n"):
            with self.subTest(source=source):
                self.write_source("kernel/iuos/__init__.py", source)
                self.assert_rejected("production code cannot import tests")

    def test_allowed_imports(self):
        sources = {
            "domain/model.py": "from __future__ import annotations\nimport dataclasses\nfrom . import resource\n",
            "ports/api.py": "from ..domain import model\n",
            "ring0/bridge.py": "import ctypes\nfrom .. import domain, ports\n",
            "engine/solver.py": "import ortools.sat\nfrom iuos import domain, ports, ring0\n",
            "engine/verifier.py": "from z3 import Solver\n",
            "engine/st_codegen.py": "import z3\n",
            "adapters/industrial.py": "import iuos.domain, iuos.ports\n",
            "app/server.py": "from iuos import adapters, domain, engine, ports, ring0\n",
        }
        for path, source in sources.items():
            self.write_source(f"kernel/iuos/{path}", source)
        self.assertEqual(check_repository(self.root), ([], []))

    def test_demo_tokens_are_forbidden_only_in_core(self):
        self.write_source("deploy/scenarios/example.json", '["WO-17"]\n')
        self.write_source("tests/fakes/example.py", 'ORDER = "WO-17"\n')
        self.assertEqual(check_repository(self.root), ([], []))
        cases = (
            ("kernel/iuos/domain/model.py", 'ORDER = "WO-17"\n'),
            ("kernel/iuos/domain/example.json", '["WO-17"]\n'),
            ("crates/iuos-ring0/src/lib.rs", '// "WO-17"\n'),
        )
        for path, source in cases:
            with self.subTest(path=path):
                self.write_source(path, source)
                self.assert_rejected(f"{path}: forbidden scenario token 'WO-17'")
                (self.root / path).unlink()

    def test_simulator_branch_variants(self):
        path = "kernel/iuos/app/server.py"
        cases = (
            ('deployment_mode == "simulator"', "forbidden scenario token"),
            ("deployment_mode=='simulator'", "forbidden simulator deployment comparison"),
            ('"simulator" == settings.deployment_mode', "forbidden simulator deployment comparison"),
        )
        for condition, message in cases:
            with self.subTest(condition=condition):
                self.write_source(path, f"if {condition}:\n    pass\n")
                self.assert_rejected(message)

    def test_rust_cumulative_budget(self):
        for index in range(4):
            self.write_source(f"crates/iuos-ring0/src/part{index}.rs", "// line\n" * 300)
        self.assertEqual(check_repository(self.root), ([], []))
        self.write_source("crates/iuos-ring0/src/overflow.rs", "// line\n")
        self.assert_rejected("1201 total Rust lines exceed the 1200-line budget")

    def test_csharp_cumulative_budget(self):
        self.write_source("desktop/host/First.cs", "// line\n" * 175)
        self.write_source("desktop/host/Second.cs", "// line\n" * 175)
        self.assertEqual(check_repository(self.root), ([], []))
        self.write_source("desktop/host/Overflow.cs", "// line\n")
        self.assert_rejected("351 total C# lines exceed the 350-line budget")
