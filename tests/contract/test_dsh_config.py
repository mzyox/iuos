"""Validate the IUOS SOPs and compose the patch with the installed DSH CLI."""

import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[2]
SKILLS = ROOT / "dsh" / "skills"
PATCH = "dsh/cordis.patch.yml"
TOOL_PREFIX = "mcp__iuos__"
SCHEDULING = (
    "iuos_snapshot", "iuos_diagnose", "iuos_plan_schedule",
    "iuos_verify_plan", "iuos_stage_dispatch", "iuos_approval_status",
)
RECOVERY_TOOLS = {"iuos_audit_trace", "iuos_stage_recovery"}
TOOL_REFERENCE = r"\b(?:mcp__[\w-]+__[\w-]+|iuos_\w+)\b"


class DshConfigTests(unittest.TestCase):
    def test_skill_frontmatter_and_tool_contract(self):
        files = {path.parent.name: path for path in SKILLS.glob("*/SKILL.md")}
        self.assertEqual(set(files), {"shift-scheduling", "fault-recovery", "process-kitting-scheduling"})
        for name, path in files.items():
            with self.subTest(skill=name):
                document = path.read_text(encoding="utf-8")
                # Each SOP uses a two-field header with a plain, single-line description.
                frontmatter = re.match(
                    rf"\A---\nname: {name}\ndescription: [^\W\d_][^:#\n]*\n---\n",
                    document,
                )
                self.assertIsNotNone(frontmatter, f"Invalid frontmatter in {path}")
                body = document[frontmatter.end():]
                self.assertRegex(body, r"(?m)^# [^\n]*[\u4e00-\u9fff]")
                references = re.findall(TOOL_REFERENCE, body)
                expected = {TOOL_PREFIX + tool for tool in SCHEDULING}
                if name == "fault-recovery":
                    expected.update(TOOL_PREFIX + tool for tool in RECOVERY_TOOLS)
                self.assertEqual(set(references), expected)
                if name in {"shift-scheduling", "process-kitting-scheduling"}:
                    self.assertEqual(
                        tuple(dict.fromkeys(references)),
                        tuple(TOOL_PREFIX + tool for tool in SCHEDULING),
                    )
                if name == "process-kitting-scheduling":
                    for term in ("operation_dag", "precedence", "min_lag", "time_phased_material",
                                 "unavailable_windows", "sufficient_conflict_set", "critical_thresholds",
                                 "standby_resources", "StartCycle", "covered_constraints"):
                        self.assertIn(term, body)

    def test_real_dsh_composes_patch_without_diagnostics(self):
        dsh = shutil.which("dsh.cmd" if os.name == "nt" else "dsh")
        self.assertIsNotNone(dsh, "Install @deepseek-ai/dsh 0.2.2-rc.1 and put dsh on PATH")
        tmp = ROOT / ".tmp"
        tmp.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="dsh-contract-", dir=tmp) as home:
            result = subprocess.run(
                [dsh, "--profile", "sdk", "--patch", PATCH, "--dump-config"],
                cwd=ROOT, env={**os.environ, "DSH_HOME": home},
                capture_output=True, encoding="utf-8", timeout=60, check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.strip(), "")

        for disabled_id in (
            "agent-instructions", "plan-mode", "tool-bash", "tool-pwsh", "tool-jobs",
            "tool-fs", "tool-fs-search", "tool-working-directory", "tool-web",
            "tool-plugin-manager", "tool-subagent", "tool-subagent-fork", "tool-subagent-control",
            "tool-workflow", "tool-todo", "tool-goal", "tool-schedule", "tool-ask-user",
            "present", "mcp-resources",
        ):
            row = self.config_row(result.stdout, disabled_id)
            self.assertRegex(row, r"(?m)^  disabled: true$", f"{disabled_id} must be disabled")

        prompt_row = self.config_row(result.stdout, "system-prompt")
        self.assertIn("IUOS", prompt_row)
        self.assertNotIn("coding agent", prompt_row)

        mcp_row = self.config_row(result.stdout, "mcp-iuos")
        for setting in (
            r"name: ['\"]?@deepseek-ai/dsh-mcp-client['\"]?",
            r"serverName: iuos",
            r"transport: streamable-http",
            r"toolCallTimeoutMs: 120000",
            r"failOnStartupError: false",
            r"reconnect:\n      enabled: true",
        ):
            self.assertRegex(mcp_row, rf"(?m)^ +{setting}$")
        self.assertRegex(
            mcp_row,
            r"(?ms)^    url: !!js.*?process\.env\.IUOS_MCP_URL.*?http://127\.0\.0\.1:8000/mcp",
        )
        self.assertNotRegex(mcp_row, r"(?m)^  disabled: true$")

        skills_row = self.config_row(result.stdout, "skill-filesystem")
        self.assertRegex(skills_row, r"(?m)^  name: ['\"]?@deepseek-ai/dsh-skill-filesystem['\"]?$")
        self.assertRegex(skills_row, r"(?m)^    customSkillDirs:\n      - dsh/skills$")
        self.assertNotRegex(skills_row, r"(?m)^  disabled: true$")

        plugin_row = self.config_row(result.stdout, "iuos-context")
        entry = ROOT / "dsh" / "plugins" / "iuos-context" / "index.mjs"
        self.assertTrue(entry.is_file())
        # DSH emits long plugin URIs as a folded YAML scalar in deep checkouts.
        plugin_row = plugin_row.replace("  name: >-\n    ", "  name: ")
        self.assertRegex(plugin_row, rf"(?m)^  name: ['\"]?{re.escape(entry.as_uri())}['\"]?$")

    def config_row(self, dump, entry_id):
        row = re.search(rf"(?m)^- id: {entry_id}\n(?:(?:^ +[^\n]*|)\n)*", dump)
        self.assertIsNotNone(row, f"Missing top-level {entry_id!r} entry in the DSH config")
        return row[0]
