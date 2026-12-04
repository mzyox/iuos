# 原生南向参考桥

参考桥复用 ERPNext、frePPLe、FUXA 和 OpenPLC 的原生适配器。先按[根目录说明](../README.md)准备 Python 3.13 虚拟环境、独立站点配置和授权，核对目标后从仓库根目录启动服务。协议与接收器见[南向套件](../southbound_kit/README.md)。

```powershell
$python = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $python -m southbound_bridge --config iuos.toml --port 8910 --receiver-url http://127.0.0.1:8900
```

汽车混流使用 `iuos.toml`。七端口离散验证须另行制备本地配置，例如 `.tmp/native/automotive-check/ot.toml`。服务只监听本机回环地址，默认每五秒采集一次，`--poll-seconds` 可调整周期。未指定接收器时可向 `POST /api/adapter/v1/push-once` 提交本地接收器的 `receiver_url`。

## 快照与事件

`GET /api/adapter/v1/snapshot?bypass_cache=true` 复读原生数据并核对两次读取期间的业务版本。漂移时重读一次，持续漂移则返回 `409 SNAPSHOT_DRIFT`。`as_of` 取两次读取之间的整秒时刻。返回完整快照时，桥将 `snapshot_id` 与厂区、版本、水位绑定。按订单或工位过滤的结果用于局部查询。

桥在 SQLite 中按厂区和事件流分配连续序号，持久化原始信封与每个接收器的送达进度。手动推送会重发保留的事件。断点补拉接口 `GET /api/adapter/v1/events?stream_id=mes&after_sequence_no=5` 每次返回最多 100 条，下一页游标取最后一条的序号。单件位置变更会推进持久化的 `position_revision`。

- 混流缓冲区由 ERPNext 期初清单与 MES 确认的上游完工、下游开工重建。仅有聚合实绩时，`position_basis=logical_projection` 标明队列槽位来自投影。原始进入时间未知的期初单件保留 `entered_at=null`。
- 配置 FUXA 的设备提供实际观测，`evidence_kind=confirmed`。只有 MES 派工信息时，设备状态为 `unknown`，推测的工作负荷另存 `mes_workload_state`。注册和健康声明按配置给出七域能力。
- 混流供料由带日期的班次供应记录提供。`southbound.shift_supply_warehouse_id` 和 `southbound.shift_stock_uom` 指定同一厂区的逻辑供料账与单位，供应批次按 `available_at` 到达。
- 离散拓扑读取已提交 BOM、资源能力和排程记录。Job Card 的实际起止时间生成过站事件。多件工单汇总报工在无法对应单件时只出现在执行记录。
- 已有单件的主数据可通过 `southbound.unit_metadata` 按编号补充类型、状态、父件和物料属性。已配置的 `southbound.assemblies` 表达实际合装工序与子件槽位绑定。验收模板避开非正常单件和未齐套的合装工序。
- 离散物料使用 Bin 实存量、外部有效占用、Work Order 实耗及已转 WIP 和 Purchase Order 未收量。相同 WIP 实物只分给一条满足明细。配置 `inventory.quarantine_warehouses` 可显式列出隔离仓。采购未收量按库存单位折算，完全收货后从在途供应移除。

## 受控写入与恢复

默认运行模式为 `production`。自动探测带 `X-IUOS-Validation-Probe: 1` 时，生产桥在解析请求前拒绝提交、补偿与主动推送。普通写入和补偿须由宿主提供工作站决策回调，批准与厂区、动作和整个请求摘要绑定。HTTP 请求无法指定审批回调。

T2 支持桥与内核分进程运行。在双方配置的 `[southbound]` 中指定同一个 `dispatch_key_env`，指向工作站私有的高熵密钥环境变量（至少 32 字节），与带外人工签批令牌分开保管。内核只在已批准的 Saga 事务内签发特定厂区、动作和完整请求的 HMAC，桥在读取或执行签名请求前验证签名。没有配置可信回调或密钥的生产桥维持只读。参考桥只监听回环地址。

接入边界见[系统架构](../ARCHITECTURE.md)，汇聚与回放实现见 [twin_hub](../twin_hub/)。

本机专属验证项目可通过 `--environment-mode validation --test-order-id <工单>` 开启指定工单的可逆验收模板。桥核对 ERPNext、frePPLe 地址，在配置隔离虚拟 PLC 时还核对 FUXA、OpenPLC REST 与 Modbus 地址。APS 模板仅接受一条新分配和 `T1-<32位十六进制UUID>` 编号，MES 仅接受该工单的确定派工模板，PLC 仅接受该虚拟运行时的无物理映射空闲程序。已有生产程序以及未通过独立包重建核对的虚拟程序均无法通过模板检查。

提交必须使用曾签发的完整强一致快照，源版本与 `expected_revisions` 仍须有效。桥持久化原生写前证据，执行写入后独立复读。回读失败时执行补偿，结果未知或补偿失败时保留恢复回执。人工改动返回 `409 RECOVERY_REQUIRED` 和 `error.details.recovery_preview`，经确认的最新预览通过 `reviewed` 回传。恢复允许原生修改时间推进，回执记录实际恢复版本。

SQLite WAL 默认存放于厂区 `state_dir/southbound.sqlite3`。`--ledger` 可显式指定路径。重启沿用该账本，保留事件水位、补偿凭据、未结写入及幂等回执。补偿凭据只在本机保管。

## 双厂区验证

本次公开源码未重跑双厂区真栈。以下验收会写入服务，须先获授权并记录基线，结束后核对复原。仅在独占本机验证项目具备隔离工单、ERP/APS 主数据、FUXA 点位和虚拟 OpenPLC 基线后执行。

```powershell
$env:IUOS_RUN_SOUTHBOUND_CONFORMANCE = '1'
try { & $python scripts/verify.py } finally { Remove-Item Env:IUOS_RUN_SOUTHBOUND_CONFORMANCE }
```

两份 `.tmp/southbound-conformance/<plant_namespace>.certificate.json` 记录各域声明能力的实测状态。同目录的证据文件保存独立原生回读、有效业务基线验证结果及主服务耗时。

混流验证夹具临时建立该厂区专用的 FUXA 内部设备，核对虚拟传感输入和采样时间，结束时删除夹具。离散验证从 FUXA 读取绑定到隔离虚拟 OpenPLC 的 Modbus 点位，并验证虚拟控制程序的写入与恢复。两种证据均来自本机验证系统。
