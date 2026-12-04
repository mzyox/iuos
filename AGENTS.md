# IUOS Engineering Constitution (`AGENTS.md`)

> These rules apply to contributors and coding agents in this repository. `scripts/arch_guard.py` checks selected source roots, size budgets, kernel imports and forbidden literals. `scripts/verify.py` adds builds and tests. Review the remaining design and operational constraints manually.

## 1. Mission & Non-Negotiable Architecture
IUOS is a clean-slate Industrial Ubiquitous Operating System composed of four strictly decoupled layers:
1. **Desktop Shell (`desktop/`)**: Thin Windows WebView2 shell (`IUOS.exe`, C# host ≤ 350 lines, zero business logic) + native TypeScript Industrial Cockpit & Ring-0 Human Approval UI built with Node.js.
2. **Agent Host (`dsh/`)**: Upstream **DeepSeek Harness (`@deepseek-ai/dsh`)** — NEVER fork or patch upstream `dsh` internals. Extend ONLY via `dsh/cordis.patch.yml`, lightweight Cordis plugins (`dsh/plugins/`), and Markdown SOP skills (`dsh/skills/`).
3. **Deterministic Kernel (`kernel/` + `crates/iuos-ring0/`)**:
   - **Rust (`crates/iuos-ring0`)**: Minimal Ring-0 security core (6R exclusive leases, HMAC-SHA256 one-time approval tokens, SHA-256 hash-chained audit log, single JSON C-ABI `iuos_ring0_call`). Total Rust source ≤ 1,200 lines.
   - **Python (`kernel/iuos/`)**: Hexagonal clean architecture (`domain` ← `ports`/`ring0` ← `engine`/`adapters` ← `app`). Exposes exactly **8 orthogonal MCP tools** (`/mcp`) + Cockpit/Approval REST & SSE API (`/api/v1/*`).
4. **Native Industrial Stack (`deploy/`)**: Real open-source Docker stack ONLY (**ERPNext v16**, **frePPLe 9.19**, **FUXA**, **OpenPLC v4**). NO production simulator cluster. In-memory fakes live EXCLUSIVELY under `tests/fakes/`.

## 2. Hard Anti-Bloat & Boundary Rules
1. **File Length Ceiling**: Every source file (`.py`, `.ts`, `.tsx`, `.rs`, `.cs`) MUST be **≤ 350 lines** (hard CI failure at **> 400 lines**). Split cleanly by single responsibility before approaching 300 lines.
2. **Function Length Ceiling**: Every Python function/method MUST be **≤ 70 lines** (hard failure at **> 90 lines**).
3. **Strict Unidirectional Python Imports**:
   - `iuos.domain` → Python 3.13 stdlib ONLY (`dataclasses`, `enum`, `typing`, `datetime`, `hashlib`). Zero third-party dependencies and zero imports from other `iuos.*` subpackages.
   - Entire `kernel/iuos` third-party dependency budget: ONLY `ortools` (in `iuos.engine.solver`) and `z3` (in `iuos.engine.verifier` & `iuos.engine.st_codegen`). Everything else (HTTP, SSE, MCP, SQLite WAL, Modbus-TCP, TOML config, testing) uses Python 3.13 stdlib!
   - `iuos.ports` → `iuos.domain` ONLY.
   - `iuos.ring0` → `iuos.domain` and `iuos.ports` ONLY.
   - `iuos.engine` → `iuos.domain`, `iuos.ports`, `iuos.ring0` ONLY. NEVER import `iuos.adapters` or `iuos.app`.
   - `iuos.adapters` → `iuos.domain`, `iuos.ports` ONLY. NEVER import `iuos.engine` or `iuos.app`.
   - `iuos.app` → Composition root & thin HTTP/MCP transport handlers ONLY. Zero solver/Z3/business logic.
4. **Zero Scenario/Demo Hardcoding in Core**:
   - `kernel/iuos/` and `crates/iuos-ring0/` MUST NEVER contain demo order/part/fixture literals (`WO-17`, `WO-101`, `WO-102`, `WO-103`, `GEARBOX-HS7`, `MS-HOUSING`, `fixture_F9`, `observe_replan_probe`, `morning-shift`).
   - All scenario/plant data belongs in `deploy/scenarios/*.json` or `dsh/skills/*.md`.
5. **Production Zero Simulator Leakage**:
   - `kernel/iuos/` MUST NEVER import `tests` or `tests.fakes`, and MUST NEVER branch on `deployment_mode == "simulator"`.
6. **Ring-0 Safety Invariant (Out-of-Band Approval)**:
   - MCP tools MUST NEVER mutate external industrial systems (APS/MES/PLC) directly.
   - `iuos_stage_dispatch` ONLY stages a pending approval ticket after verifying a valid Z3 certificate and fresh optimistic lock versions.
   - Physical execution happens ONLY via `POST /api/v1/approvals/{approval_id}/decision` authenticated by an out-of-band workstation approval token (never exposed to MCP/LLM) + HMAC digest verification + independent post-write read-back + SQLite WAL reverse compensation on failure.
7. **Tool Surface Budget**:
   - Keep the MCP surface strictly to the **8 orthogonal tools** defined in `ARCHITECTURE.md` (`iuos_snapshot`, `iuos_diagnose`, `iuos_audit_trace`, `iuos_plan_schedule`, `iuos_verify_plan`, `iuos_stage_dispatch`, `iuos_approval_status`, `iuos_stage_recovery`). Do NOT add overlapping or scenario-specific MCP tools.

## 3. Repository Discipline & Verification Gate
- **Python interpreter**: use the Windows x64 Python 3.13 virtual environment from [the setup guide](README.md).
- **Mandatory verification command** after every change:
  ```powershell
  & .\.venv\Scripts\python.exe scripts/verify.py
  ```
- Never weaken tests, never disable `arch_guard.py` checks, and never leave dead code or temporary files inside tracked directories (put runtime artifacts under `.tmp/`).
