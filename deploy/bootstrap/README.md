# Native stack setup

Use a dedicated, authorized Windows workstation with Docker Desktop's Linux engine. Run from the repository root. Fresh deployment has not been verified. The industrial script can discover existing projects by port and reuse their Compose files. Do not use auto-discovery on shared machines. Seeding, resets, PLC uploads and live tests change the selected systems. Require isolated volumes and loopback ports, a backup, independent read-back and a restoration plan.

For a new lab, copy the [empty environment template](../.env.example) to a private deploy/.env, supply the three initialization passwords and clear conflicting shell overrides. These passwords are separate from adapter credentials. Assign a unique Compose project name and set IUOS_NATIVE_COMPOSE_PROJECT to the same name for bootstrap. Use the explicit Compose command in the [root guide](../../README.md) for provisioning. The commands below manage an existing, dedicated lab.

| Compose variable | Purpose |
| --- | --- |
| `IUOS_ERPNEXT_DB_ROOT_PASSWORD` | MariaDB root password |
| `IUOS_ERPNEXT_ADMIN_PASSWORD` | Initial ERPNext Administrator password |
| `IUOS_FREPPLE_DB_PASSWORD` | PostgreSQL password for frePPLe |
| `IUOS_FUXA_TAG` | Optional FUXA image tag |

```powershell
.\scripts\industrial.ps1 -Action Start
.\scripts\industrial.ps1 -Action Status
```

Wait for `erpnext-init` to finish and the service endpoints to respond before seeding. Use `-Action Stop` to stop the services with their volumes intact. Set `IUOS_NATIVE_COMPOSE_PROJECT` to manage existing containers by Compose project label. The default project is defined in [deploy/compose.yml](../compose.yml).

ERPNext listens on loopback port `18080` with site name `frontend`, frePPLe on `8085`, FUXA on `1881`, and OpenPLC Runtime v4 on HTTPS port `8443`. Modbus TCP on host port `1502` maps to container port `502`.

## Credentials and compiler

Copy `iuos.toml.example` to `iuos.toml`. Provision these credentials and export them in the launcher and test shells. Seed accounts require create and submit permissions for the records they provision.

Complete the ERPNext Setup Wizard and enable a fiscal year covering the sample date before seeding a fresh site.

| Variables | Where to provision them |
| --- | --- |
| `IUOS_ERPNEXT_API_KEY`, `IUOS_ERPNEXT_API_SECRET` | ERPNext API user with permission to provision the selected sample. The automotive sample uses Sales Order and custom planning fields. The machining sample uses BOM, Work Order and Job Card. |
| `IUOS_FREPPLE_USER`, `IUOS_FREPPLE_PASSWORD` | frePPLe API user with planning data and manufacturing order allocation permissions. |
| `IUOS_OPENPLC_USER`, `IUOS_OPENPLC_PASSWORD` | Runtime account provisioned through OpenPLC Editor with upload, snapshot and runtime start access. |
| `IUOS_FUXA_USER`, `IUOS_FUXA_PASSWORD`, `IUOS_FUXA_API_KEY` | For a secured FUXA instance, add the applicable `username_env`, `password_env` or `api_key_env` entries under `[fuxa]`. Seeding requires project and plugin access. |

To seed an OpenPLC snapshot or the machining sample, build [STruC++ v0.7.0](https://github.com/Autonomy-Logic/STruCpp/tree/v0.7.0) with `npm ci` and `npm run build`. The seeder checks `--compiler-dir`, `IUOS_STRUCPP_DIR`, `.tmp/strucpp`, `.tmp/native/strucpp`, and the configured `compiler_command`.

## Seed a shift

```powershell
.\scripts\industrial.ps1 -Action Seed
python -B deploy/bootstrap/seed_stack.py --export-scenario .tmp/native/automotive-shift.json
```

The default [automotive shift](../scenarios/automotive_shift.json) contains four mixed-model orders, 18 vehicles, four opening work-in-process units, four lines and three directional changeover matrices. It uses the Asia/Shanghai 08:00 planning calendar. Use a lab database for the synthetic records. Seeding writes the planning records to ERPNext and frePPLe and exports their read-back to `.tmp/native/automotive-shift.json`. The read-only export command reads the records again after changes in either native application. The resulting file uses the same schema as the standalone automotive CP-SAT planner.

Use the repository Python environment with IANA timezone data available (`tzdata` on Windows). The automotive optimizer uses whole seconds and whole changeover points.

The automotive scenario defines its own date and shift calendar. Reseeding reuses matching records.

To use the automotive shift in IUOS.exe, set `planning_model = "automotive-sequence"` and the plant namespace in `[runtime]`. Point ERPNext and frePPle at the services for that plant. The runtime and snapshot export read the shift date, local start time and timezone from the ERPNext **IUOS Automotive Planning Rules** document. Seed input JSON is used when provisioning sample data. For an existing sample, rerun the seed to add and backfill the calendar fields. The seed preserves values already present in ERPNext.

The desktop launcher, kernel and seed scripts select one private JSON file in this order.

1. The connections_file setting in [runtime].
2. The IUOS_CONNECTIONS_FILE environment variable.
3. The optional .tmp/native/connections.json beside the selected TOML.

Relative paths resolve from the TOML directory. An unreadable, malformed or mismatched explicit selection stops startup without trying another file. The optional default skips entries for other sites. Each service section must match its configured base_url exactly, including the port and any trailing slash. Use api_key and api_secret for erpnext, username and password for frepple and openplc, and the configured login fields for fuxa. Assign distinct *_env names to each credential. Nonempty credentials already in the environment take precedence. Clear them before switching sites. The launcher validates the profile with IUOS_PYTHON (default python.exe on PATH) and never exports saved credentials to child environments.

Set `compose_project` to the existing automotive Compose project name to keep the launcher on the same project when the services are stopped.

The automotive cockpit reads the native planning records when you view the shift. The existing MCP planning tool schedules the whole mixed-model shift and returns a candidate, which the verification tool checks independently against the latest native inputs. The automotive profile supports planning and verification. Workstation dispatch through ERPNext Work Orders and Job Cards remains available on the machining profile, with an explicit scenario and a runtime config set to the matching UTC planning calendar.

## Replay a material delay

The automotive sample uses the **IUOS Automotive Planning Rules** material requirements and two **IUOS Automotive Material Supply** records. Install the sample with `scripts/industrial.ps1 -Action Seed` on the automotive test instance. The opening record supplies two packs at 08:00, and `MAT-ASN-01` supplies another three. The material verifier reconstructs the ledger independently and applies a receipt before consumption at the same second.

In ERPNext, find `MAT-ASN-01` in **IUOS Automotive Material Supply**. Save its **Available Time** as 08:10:00, 08:41:00, or 08:51:00 for each run. In IUOS, repeat “把这 18 辆车排上总装线，检查物料是否齐套，并说明交期影响。” Automotive planning defaults to earliest completion. A fresh read reflects edits and invalidates candidates tied to the previous inputs. Use `--export-scenario` to export the current native values after editing them.

Restore the configured arrival times with `scripts/industrial.ps1 -Action ResetMaterials`. This updates only **Available Time** on the matching ERPNext supplies. Regular seeding preserves operator-edited arrival times and reports a mismatch if they differ from the scenario.

## Machining sample

```powershell
.\scripts\industrial.ps1 -Action Seed -Config .tmp/machining.toml -Scenario deploy/scenarios/sample_shift.json -CompilerDir .tmp/strucpp
```

The machining seeder provisions workstations, items, submitted BOMs and Work Orders with Job Cards in ERPNext, plus resources, calendars, skills, operations and demands in frePPLe. Set native servers to UTC for exchanging datetimes. Enable `custom_order_fields = true` for the machining runtime after initialization.

FUXA gets one Modbus device per resource and polls the declared telemetry tags every 500 ms. Tags map to consecutive holding registers from the scenario's `control.start_addr` with `control.unit_id`. The internal runtime endpoint defaults to `openplc:502` and can be set with `control.fuxa_endpoint`. For a custom layout, ensure the OpenPLC Modbus configuration covers the declared tags. The sample bundle exposes eight holding registers.

The legacy morning-shift importer prefixes ERPNext and frePPLe workstation IDs with `MS-` while FUXA retains the original machine IDs. For that lab, set `runtime.timezone = "Asia/Shanghai"` and add the following top-level table to `iuos.toml`. IUOS uses each physical machine once and counts reservations under either name against the same capacity. Each telemetry poll still requires the equipment's actual readings.

```toml
[resource_aliases]
M1 = "MS-M1"
M2 = "MS-M2"
```

The machining seeder writes credentials and the ERPNext work order IDs to `.tmp/native/connections.json`. Keep that file private. For a TOML in another directory, explicitly select the intended file. The launcher starts Docker in the background by default. Use -SkipDocker for a desktop-only launch or -WaitDocker to wait for the startup command. Check readiness separately.

## Seed and compile OpenPLC

```powershell
.\scripts\industrial.ps1 -Action Seed -SeedOpenPlcSnapshot
python -B deploy/bootstrap/seed_stack.py --seed-openplc-snapshot --compiler-dir .tmp/strucpp
python -B deploy/bootstrap/compile_openplc.py .tmp/strucpp .tmp/program.st .tmp/prior.zip .tmp/program.zip
```

The snapshot command rebuilds the current `program.st` and publishes a Runtime v4 snapshot containing `program.st` and the matching `program.zip`. An empty runtime receives a minimal idle program. Scenario seeding starts the lab PLC for Modbus polling. The standalone command preserves an explicitly stopped runtime.

Set `resource_id` for one managed resource or `resource_ids` for the equipment sharing the endpoint, for example `["mill-east", "mill-west"]`. Set `compiler_command = ["python", "deploy/bootstrap/compile_openplc.py", ".tmp/strucpp"]` to enable PLC dispatch. IUOS appends the source path, prior Runtime ZIP path and output ZIP path. A source without an IEC `CONFIGURATION` receives a 20 ms task in the compiler input. The bundle keeps the original source bytes and carries forward `conf/modbus_slave.json` when available. Fresh bundles bind `0.0.0.0:502` and expose eight holding registers. [OpenPLC v4 upload workflow](https://github.com/Autonomy-Logic/openplc-runtime/blob/v4.4.0/docs/EDITOR_INTEGRATION.md)

## Live integration tests

Run against the seeded Docker stack with the adapter credentials still exported. Configure OpenPLC resource IDs to cover the seeded equipment. The suite chooses a seeded single-operation work order, or uses `IUOS_NATIVE_INTEGRATION_ORDER` when supplied. It starts a test-owned kernel and temporary WAL to exercise the live Docker services.

The live commit test updates the configured APS and MES. With a compiler configured it also uploads a project to OpenPLC, checks the installed version, and restores the previous project. A partial-cell plan exercises the approved standby blocks for the remaining members of a recognized lab project. Use a disposable stack for these write tests. The health and snapshot test reads the running services.

```powershell
$env:PYTHONPATH = "kernel;."
$env:IUOS_RUN_NATIVE_INTEGRATION = "1"
$env:IUOS_NATIVE_INTEGRATION_CONFIG = "path/to/machining.toml"
python -B -m unittest tests/integration/test_native_stack_e2e.py
```

## 原生工单与库存闭环

以下现场验收均须另行制备隔离环境。仓库不含验证站点的私有配置、卷、镜像缓存或覆盖文件。须先确认独占项目、端口、授权和复原方案，不得复制其他工作站的连接文件。

在已安装仓库内 `iuos_mes` 应用的 `iuos-auto-validation` 验证栈中运行。应用更新后先清理 frontend 站点缓存并重启后端和 worker。以下命令从仓库根目录执行，沿用本机连接配置和已构建的 Ring-0。验收使用独立的 `plant.default.discrete` 厂区，另外一张外部工单只参与生产预留。

```powershell
$env:PYTHONPATH = "kernel;."
$env:IUOS_RUN_ERP_CLOSED_LOOP = "1"
python -B -m unittest -v tests.integration.test_native_erp_closed_loop
```

单独建账或复位可运行 `python -B -m deploy.bootstrap.seed_discrete seed` 或 `python -B -m deploy.bootstrap.seed_discrete reset`。这些操作会冲销该验证厂区及其外部预留夹具的活动单据，并清理同前缀的 frePPLe 事务。已提交的库存和采购历史保留冲销凭证，主数据可复用。复位逐仓核查实收、在途、生产预留和计划数量归零。

生产连接在独立配置中保留 ERPNext、frePPLe、Ring-0 和凭据设置，按下面的方式填写现场标识。每个厂区和每个运行实例使用独立状态目录。示例为验证站点，现场应按实际仓名和时区填写。

```toml
[runtime]
plant_namespace = "plant.default.discrete"
planning_model = "discrete_job_shop"
execution_source = "job_card"
shift_start = "00:00"
timezone = "UTC"

[inventory]
source_warehouses = ["D3-raw - IUOS"]
wip_warehouse = "D3-wip - IUOS"

[resource_aliases]
"plant.default.discrete:D3-M1" = "D3-M1"
"plant.default.discrete:D3-M2" = "D3-M2"
```

`runtime.shift_started_at` 仅供固定班次回放。现场留空时按厂区时钟和班次起点重新计算。工单厂区取自 `custom_iuos_plant_namespace`，可选的 `custom_iuos_due_s` 以班次起点为零。报工由 ERPNext 制造人员在 Job Card 登记，也可使用 ERPNext 的 `iuos_mes.job_card.transition` 方法提交带时区的整秒时间和原单 modified。受管卡按一个作业区间、一次足量完工处理。IUOS 仅下发未开工卡的工位、计划时间和工艺版本。

在 `[runtime]` 或 `[erpnext]` 显式配置 `execution_source = "job_card"` 时，必须同时配置 `[inventory]`。源仓可以有多个，WIP 仓须独立。缺少库存配置时，服务会在连接 ERPNext 前拒绝启动。

排程、独立校验和开工检查均按仓库和物料核算。未转移的需求使用工单用料行指定的源仓，其他源仓的余量不能抵扣。已转移且尚未耗用的数量占用 WIP 仓，同一 WIP 仓接收多个源仓转料时共用一份实物余额。只重排部分工单时，仍须扣除其他已开工工单尚未核销的 WIP 占用。已耗用数量不再重复扣减。采购单只计未收部分，直送 WIP 的采购在收货前后都只计入 WIP 仓。

库存和工单版本随计划进入审批，在暂存及决定时重新核对。执行端与排程端的批量快照同时返回厂区占用和选定工单的版本，空集合不触发网络请求。

## 离散验证厂区的 OT 点位

以下命令在仓库根目录使用已建好的 `iuos-auto-validation` 项目。专用 Compose 覆盖固定本地镜像摘要和回环端口，FUXA 使用 38881，OpenPLC HTTPS 使用 38443，Modbus TCP 使用 31502。容器间的 FUXA 轮询地址为 `openplc:502`。

```powershell
$env:PYTHONPATH = "kernel;."
$lab = ".tmp/native/automotive-check"
docker compose -p iuos-auto-validation --env-file "$lab/compose.env" -f deploy/compose.yml -f "$lab/compose.override.yml" -f deploy/compose.validation-ot.yml up --no-deps --pull never -d fuxa openplc
python -B -m deploy.bootstrap.seed_ot prepare
$env:IUOS_RUN_OT_POINTS = "1"
python -B -m unittest -v tests.integration.test_native_ot_points
```

`prepare` 为本地验证项目生成 `ot.toml` 与私有 `ot-connections.json`。首次配置使用 OpenPLC 首用户开户 API，后续复用该账户。种子使用 `.tmp/native/strucpp` 离线构建安全空闲程序并上传至验证控制器。FUXA 复用本地项目卷中的 Modbus 插件，首次安装使用 FUXA 插件管理 API。离线安装须自行准备并核验插件及其依赖，禁止复用其他站点的卷。

设备与点位均由 `deploy/scenarios/discrete_ot.json` 给出。每个工位顺序占用四个连续的易失 Modbus 字，依次为状态、摄氏度、告警码、功率。FUXA 地址从 1 开始，FC03 地址从 0 开始。每个 FUXA 设备与 frePPLe 资源使用相同的厂区前缀，通过 `resource_aliases` 对应一个 ERPNext Workstation。三个工位共用一个 OpenPLC 项目，所有点均用于验证设备观测，无执行器接线。

`python -B -m deploy.bootstrap.seed_ot reset` 在专用验证控制器重新装入空闲程序，将项目恢复为 RUNNING，重新启用三个设备，并核验十二个零读数。`python -B -m deploy.bootstrap.seed_ot check` 只读检查源程序、离线包、运行状态、FC03 字与 FUXA 观测。测试通过 `seed_ot.seed_plant` 建立两台同角色设备与后道工位，结束时通过 `seed_ot.reset_plant` 清理工单和 APS 事务。离散 ERP 与离散 OT 套件共享厂区，请串行运行。


## 电池模组厂区的引导与验收

在仓库根目录使用专用验证栈 `iuos-auto-validation`。电池与离散场景共用 FUXA 和 OpenPLC，请串行运行。下列命令在 `.tmp/native/automotive-check/battery-ot.toml` 生成七端口配置，复用验证栈凭据，状态目录为 `.tmp/state/battery-ot`。

```powershell
$py = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
$env:PYTHONPATH = 'kernel;.'
$env:PYTHONDONTWRITEBYTECODE = '1'
& $py -m deploy.bootstrap.seed_battery_ot prepare
& $py -m deploy.bootstrap.seed_battery_ot check
& $py -m deploy.bootstrap.seed_battery_ot reset
```

`check` 核对收货前的期初账、BOM、备用机停机窗和二十个空闲点位。`reset` 冲销本场景的交易和 BOM，核查仓库余额与预留归零，清理 frePPLe 事务和本次停机窗，并恢复离散厂区的三工位、十二个零读数。ERPNext 保留已冲销的凭证，设备、物料及仓库主数据可复用。

完整闭环测试自行引导和复位。使用相同的 Python 环境运行以下命令。排程基准不需要容器，已纳入 `scripts/verify.py`。

```powershell
$env:IUOS_RUN_SECOND_INDUSTRY_E2E = '1'
& $py -m unittest -v tests.integration.test_native_second_industry_e2e
& $py -m unittest -v tests.contract.test_scheduling_benchmarks
```
