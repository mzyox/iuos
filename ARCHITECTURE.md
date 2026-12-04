# IUOS Architecture Specification

## 1. Layer Dependency DAG
```text
desktop/host (C# WebView2 ≤350L) ── starts and supervises ──▶ kernel (:8000)
desktop/ui   (native TypeScript) ── REST/SSE + out-of-band token ──▶ kernel/iuos/app
kernel/iuos/app ── SDK JSON-RPC over stdio ──▶ dsh --profile sdk
dsh/         (DeepSeek Harness)  ── Streamable HTTP MCP (/mcp) ──▶ kernel/iuos/app

kernel/iuos/app      (Composition Root, HTTP/SSE, MCP Server)
   ├──▶ kernel/iuos/engine   (graph_sync, solver, verifier, st_codegen, approval, saga)
   ├──▶ kernel/iuos/adapters (erpnext_order, erpnext_capp, erpnext_mes, frepple_aps, fuxa_scada, openplc)
   ├──▶ kernel/iuos/ring0    (Rust ctypes FFI bridge)
   └──▶ kernel/iuos/ports    (6 Domain Protocols + Ring0Port + ApprovalStorePort)
            └──▶ kernel/iuos/domain (6R Resource, SemanticEntity, Constraint, Plan, Cert, Approval, Saga)
```

The desktop build strips TypeScript types with Node.js and embeds the cockpit HTML, CSS and JavaScript in `IUOS.exe` with zero desktop `node_modules`. The kernel launches the upstream DeepSeek Harness SDK on demand. The desktop host puts the kernel and its descendants in a Win64 job configured with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, so Windows cleans up the process tree when the host exits.

## 2. Six Domain Adapter Ports (`kernel/iuos/ports/industrial.py`)
| Domain | Port Protocol | Native Software | Read / Write Boundary |
| :--- | :--- | :--- | :--- |
| ERP | `OrderPort` | ERPNext v16 Work Order | **Read-only** authoritative order source |
| CAPP | `ProcessPort` | ERPNext Submitted BOM (`docstatus=1`) | **Read-only** authoritative process spec |
| MES | `ExecutionPort` | ERPNext Work Order / Job Cards | Read + optimistic-lock write + read-back + compensate |
| APS | `SchedulePort` | frePPLe Community 9.19 | Read + optimistic-lock write + resource isolation + compensate |
| SCADA | `TelemetryPort` | FUXA (500ms Modbus poll) | **Read-only** physical telemetry (STOPPED/overheat overrides APS) |
| PLC | `ControlPort` | OpenPLC Runtime v4 (HTTPS + Modbus-TCP) | Read snapshot/registers + ST→C++ compile/load + read-back + rollback |

An OpenPLC endpoint can represent a cell with several configured resource IDs. Each resource shares the runtime program version and Modbus register sample. For a partial-cell dispatch, verification builds a complete project and proves that the unassigned equipment's StartCycle outputs stay false for every input. The ticket lists the affected standby equipment, and the dispatch leases all members of the shared project.

The PLC certificate includes `st_proof_model`. Z3 checks each program in the supported Boolean ST subset for a counterexample to `StartCycle => MachineReady AND SafetyInterlockOk AND EmergencyStopN`. Every input is free to be true or false. Interpreting the result on a machine assumes the three inputs truthfully report readiness, interlock clearance and emergency stop release on each scan. For standby equipment the stronger invariant is `StartCycle = FALSE` for every input valuation.

The separately supplied compiler instantiates each IEC program separately. The supplied lab defines telemetry holding registers and leaves the program-level `StartCycle` outputs and interlock inputs unconnected to physical pins. Physical stop behavior depends on a commissioned per-machine I/O mapping. OpenPLC project uploads and frePPLe grid/REST deletes are separate from their preceding reads. IUOS serializes its writers and validates versions and read-back, while direct external writers can race those service calls.

FUXA health and the PLC register image can invalidate an equipment assignment. Only ERPNext supplies execution actuals. Station clients POST an identified, timestamped event to `iuos_mes.station_event.record`. The MES checks the same reporting permissions and interlocks as a human report, and commits the unique event receipt in the same transaction as the progress update. IUOS reads accepted Job Cards or dispatch records before rolling the schedule forward.

Before partial dispatch, the adapter accepts only an idle local-Boolean program or verified IUOS program instances. It rebuilds the installed source using the recognized Modbus register layout and checks every unpacked package file. Unknown source, hardware bindings, or extra project files prevent staging. The check is cached for the exact installed source and package hash.

## 3. Rust Ring-0 Microkernel (`crates/iuos-ring0`)
Uses an opaque instance handle and a single JSON command entrypoint.

- `iuos_ring0_create(secret_ptr) -> *mut Ring0Handle`
- `iuos_ring0_call(handle, req_json_ptr) -> *mut c_char`
- `iuos_ring0_free_string(ptr)`
- `iuos_ring0_destroy(handle)`

Operations:
1. `lease.acquire` / `lease.release` / `lease.status`: Exclusive 6R resource locking with monotonic `epoch` fencing and TTL.
2. `token.mint` / `token.verify_and_consume`: One-time HMAC-SHA256 approval tokens bound to `(approval_id, change_digest, cert_id, epoch, expires_at)`. Ring-0 rejects reuse after consumption within its trusted state. Rolling back the entire database together with trusted state is outside the local guarantee. See [operational limits](BATCH2_OPERATIONS.md).
3. Ring-0 prepares each approval audit entry. The kernel commits the entry and ticket together in the Saga SQLite database before Ring-0 extends its SHA-256 chain. Startup verifies the persisted entries and ticket digests before accepting requests. Only one kernel may own a state directory. A pending ticket expires on restart, and an accepted decision recovers its outcome and receipts from the Saga WAL. `audit.list` and `audit.verify_chain` cover the restored history.

## 4. MCP Tool Contract (`POST /mcp` — Streamable HTTP, 8 Tools)
1. `iuos_snapshot(domains?, work_order_ids?, resource_ids?)`: Freshly syncs `SemanticGraph` (clearing stale cache; SCADA fault overrides APS state) and returns compact structured state.
2. `iuos_diagnose(work_order_ids?)`: Cross-domain invariant & drift detector (telemetry fault vs planned machine, CAPP vs MES/PLC version mismatch, 6R capability gaps).
3. `iuos_audit_trace(limit?)`: Returns Rust Ring-0 hash-chained audit entries and chain integrity status.
4. `iuos_plan_schedule(work_order_ids?, horizon_min?, objective?)`: Runs OR-Tools CP-SAT single/multi-order solver over live 6R resources and stores an immutable `CandidatePlan` (`plan_id`).
5. `iuos_verify_plan(plan_id, include_plc_codegen?)`: Runs Z3 SMT counterexample refutation (`UNSAT` = verified; `SAT` = counterexample rejected). When PLC update is needed, generates IEC 61131-3 ST and proves safety interlocks via AST + Z3. Issues `cert_id`.
6. `iuos_stage_dispatch(plan_id, cert_id, reason?)`: Re-verifies live optimistic versions, checks `cert_id`, stages a Tier-3 `ApprovalTicket` (`approval_id`), emits `approval.staged` SSE event, and stops before any write.
7. `iuos_approval_status(approval_id)`: Returns current status (`pending`, `committed`, `rejected`, `rolled_back`, `recovery_required`) and per-system read-back receipts.
8. `iuos_stage_recovery(tx_id, reason?, reconcile_control?, reconcile_records?)` stages a recovery ticket for an incomplete Saga. An unrecognized PLC project can be reconciled by binding its observed hash and runtime to the proposed backup. For ambiguous APS/MES receipts, record reconciliation shows each current row, revision and proposed restoration or deletion. Changes after staging require a new review.

## 5. Out-of-Band Approval & Cockpit API (`/api/v1/*`)
- `GET /api/health`: Version, Ring-0 status, adapter readiness, active plant namespace.
- `GET /api/v1/state`: Live 6R topology, orders, schedules, jobcards, pending approvals, recent audit entries.
- `GET /api/v1/events`: Server-Sent Events (`state.updated`, `approval.staged`, `approval.resolved`, `saga.progress`).
- `POST /api/v1/approvals/{approval_id}/decision`: Requires header `X-IUOS-Approval-Token` (issued out-of-band by `IUOS.exe` / operator console, never given to MCP/LLM). Approving acquires Rust 6R leases, re-syncs & re-verifies Z3 against fresh live snapshot, executes WAL-backed Saga writes (APS → MES → optional PLC) with post-write read-back, attempts compensation on failure (unresolved outcomes require recovery), and releases leases.
- Operators post actual start, finish and completed quantity in ERPNext Desk on **IUOS Dispatch Execution**. The Frappe app `iuos_mes` validates both the reporting RPC and ordinary document saves. IUOS reads posted actuals from ERPNext. Ring-0 approves APS/MES dispatch changes and records their Saga outcomes. Rolling plans with posted actuals require a timezone-qualified `as_of`.

For a validation shift, run `scripts/industrial.ps1 -Action ResetShift` from the project directory to restore configured arrivals and remove its IUOS APS and MES dispatch records. On an existing Compose site, deploy the ERPNext reporting hooks with `scripts/industrial.ps1 -Action InstallMes`. Fresh Compose sites install the app during initialization. To enable destructive demo reset on a dedicated validation site, set `iuos_validation_reset_plant` in that site's configuration to the exact validation plant namespace. A System Manager must invoke the reset. Enter historical reporting times on the ERPNext form with an explicit UTC offset.

## 6. Southbound protocol and native conformance

The [v1 protocol](southbound_kit/PROTOCOL_V1.md) defines plant registration, telemetry and MES events on plane A, and snapshots, revisions, commits and compensation on plane B. The [standalone kit](southbound_kit/README.md) contains the schema, manufacturing examples, browser dashboard and six-gate runner. It uses the Python 3.11+ standard library and has no kernel dependency.

The [native reference bridge](southbound_bridge/README.md) projects the configured IUOS industrial adapters onto the same wire format. Validation writes are limited to designated test orders and bounded APS, MES and virtual PLC templates. Production writes require an authorized workstation decision. The kernel and the eight MCP tools do not depend on the kit or the bridge.

### Constraint fidelity and coverage (K0.1)

Every plane B snapshot is checked against its translated graph and the inputs that the selected solver will read. The [fidelity checker](kernel/iuos/adapters/southbound_fidelity.py) records two SHA-256 digests. A mismatch stops translation and reports which values were missing, added or changed. Equivalent timestamp offsets and reordered sets produce the same digest. Unit routes and arrays inside arbitrary process parameters retain their order. Native graphs built without a protocol snapshot keep the default empty digests.

The [coverage registry](kernel/iuos/domain/constraint_coverage.py) declares each constraint's disposition across six stages and its current maturity. Both planning and independent verification inspect the graph against registry version `k0.v1`. A graph can faithfully describe an unsupported constraint, such as `max_wait_s`. Planning refuses that input and verification records a violation, including when the candidate came from an external planner.

A timeout without an incumbent yields `UNKNOWN`. A proven conflict keeps both `sufficient_conflict_set` and `conflict_set` and identifies the proof method. An independent feasibility certificate can be issued for a plan awaiting external action. Staging and workstation approval both require `dispatch_executable=True` and an empty `pending_external_actions` list.

### Rolling solver search and local benchmarks

Job and flow plans accept `use_warm_start` (default `True`) and `use_lns` (default `False`). Eligible visits from the selected baseline supply CP-SAT hints. A missing baseline supplies no hints. With LNS enabled, the solver can refine a feasible schedule in seeded neighborhoods, fixing the starts and resource choices of other visits. `lns_neighborhood_size` defaults to 12 and `random_seed` to 42. A seed controls search order. On a binding wall-clock budget, available CPU time can still affect the returned schedule. Search telemetry is excluded from plan identity and the independent certificate covers the selected schedule.

Run `python scripts/bench_kernel_solver.py` to measure the three search strategies and the separate freeze-window study. The benchmark uses generated plant snapshots and needs no running Workbench or native stack. The [driver](scripts/bench_kernel_solver.py) writes every observation and the per-arm summaries to `.tmp/kernel_bench_report.json`. Interpret retention and objective gaps alongside the number of verified incumbents supporting each statistic. The report separates engineering targets from the first cohort's empirical CI limits. For later comparisons, retain a copy of that report and run the driver with `--ci-baseline PATH --output NEW_REPORT` on the same hardware and configuration.
