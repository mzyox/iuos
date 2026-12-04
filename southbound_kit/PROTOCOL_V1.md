# 南向通用工业接入协议 v1

本规范冻结 T1 适配器和接收器的 HTTP 边界。业务编码由厂区分配。平面 A 接收推送，平面 B 提供一致读取、事件补拉和受控写入。生产写入由既有 Ring-0 带外审批和 Saga 编排。验收只在声明为验证环境的受控目标上写入。

## 编码与版本

资源的 `capacity` 表示同一时刻可并行占用的槽位数，默认为 1，必须为正整数。可选的 `shift_quota` 表示全班次累计处理件数上限，为正整数或 `null`。省略或填写 `null` 表示无配额上限。缓冲区的 `capacity` 表示可同时容纳的件数。

新快照应设置 `plant.capacity_semantics="concurrent_v2"`。例如，单槽产线全班可加工 48 件，应发送 `{"capacity":1,"shift_quota":48}`。旧版 1.0 流水线快照可省略语义标志或标明 `"legacy_v1_flow_quota"`。此时若某资源未提供 `shift_quota` 且 `capacity>1`，接收方将该资源解释为单槽，以原值为班次配额，并在语义图记录 `flow_resource_capacity_to_shift_quota`。显式提供 `shift_quota`（包括 `null`）或设置 `"concurrent_v2"` 时，按并行槽位解释 `capacity`。当前流水线规划器显式拒绝多槽资源。

请求及响应使用 UTF-8 JSON。对象字段名唯一，数值有限。每条请求正文至多 8 MiB。注册、健康、快照和所有事件使用字符串 `protocol_version="1.0"` 与 `schema_version="1.0"`。Schema 的 `x-routes` 将方法及路径映射到对应的请求、应答定义，`required` 明确列出必填项。可选字段缺失时省略，只有明确允许 `null` 的字段才能填空值。[机器可读定义](schemas/protocol_v1.json)

接收方默认忽略未知扩展字段的业务含义，原始字段仍参与幂等摘要。联调时可开启 `strict_unknown_fields=true` 报告未知字段。扩展在当前版本可增加可选属性。新增必填语义、修改既有枚举或单位须升级版本并协商。未知版本及闭集枚举值按格式错误处理。拓扑布局字段为 `layout`，数量用 `quantity`。带业务含义的数量如已完工量使用 Schema 规定的 `completed_quantity`。

时间戳须为带 UTC 偏移的 ISO 8601 公历整秒，如 `2026-12-03T08:00:00+08:00` 或 `2026-12-03T00:00:00Z`。拒绝时区缺失、小数秒、非法日期或闰秒。相对班次秒数与绝对时间同时提供时须指向同一瞬间。数量、槽号、时长采用整数。每种物料以一致的 `stock_uom` 表达，经南向换算后发送。

所有 4xx/5xx 返回统一结构。以下为一个版本冲突的返回包。

```json
{"error":{"code":"STALE_REVISION","message":"排程版本已变更","field_path":"$.expected_revisions","retryable":false,"details":{}}}
```

| 代码 | 调用方处理 |
| --- | --- |
| `SCHEMA_INVALID` / `TOPOLOGY_INVALID` | 按 `field_path` 修复类型、字段或实体关联后再提交。 |
| `IDEMPOTENCY_CONFLICT` | HTTP 409。相同事件 ID、流内序号、或幂等键存在不同含义，保留第一份回执。 |
| `STALE_REVISION` / `SNAPSHOT_DRIFT` | HTTP 409。重新读取一致快照并复核版本。 |
| `PRODUCTION_WRITE_FORBIDDEN` | HTTP 403。生产目标拒绝自动验收写入。 |
| `RECOVERY_REQUIRED` | HTTP 409。检查 `details.recovery_preview`，经确认传回 `reviewed`。 |
| `READBACK_MISMATCH` | 记录独立回读差异，停止后续写入并核对恢复结果。 |
| `UNSUPPORTED_CAPABILITY` | 查询能力声明，核对目标域和动作。 |

## 平面 A · 注册与事件

基址为接收器地址加 `/api/southbound/v1`。先注册，再推送。示例中的四个对象分别是四次请求。[完整推送样例](examples/push.json)

| 端点 | 正文 |
| --- | --- |
| POST `/register` | 厂区、名称、回调基址、规划模型、时区和班次起点，加版本、`environment_mode`、`declared_capabilities` 与端点能力列表 `capabilities`。重注册同一厂区会更新连接信息。 |
| POST `/ingest/telemetry` | 事件信封与 `samples[]`。每个样本包含资源、观测时间、设备状态、周期秒数、度量及告警编码。 |
| POST `/ingest/station-events` | 事件信封与 `kind,order_id,operation_id,unit_id,completed_quantity`。工位动作 `operation_start`、`operation_complete` 带 `resource_id`。缓冲动作 `buffer_enter`、`buffer_exit` 带 `buffer_id`。仅上报已确认实绩。 |
| POST `/ingest/domain-events` | 事件信封与 `domain,entity_ids,summary`。表示订单、工艺、库存等权威业务事实变动。 |

三种事件共用信封。必填 `plant_namespace, protocol_version, schema_version, source_id, stream_id, sequence_no, occurred_at, event_id`。`event_id` 全局唯一，`sequence_no` 为同厂区、同源、同流从 1 开始逐一递增的正整数。接收端在落库时生成 `received_at`。排序先归一至 UTC，再按 `(occurred_at, stream_id, sequence_no, event_id)` 定序。接收时钟仅用于审计。

同一设备的有效遥测先比较 `observed_at`，观测时间相同时按上述事件顺序取较后者。序号负责追踪流内缺口，补拉的小序号仍可能携带更新的观测。未覆盖的增量合入新快照时也要比较观测时间。旧样本进入流水并标记 `late_ignored`，不覆盖当前读数。同批部分样本过期时，回执以 `late_resource_ids` 列明被忽略的资源。

SQLite 一次事务记录事件原文、规范 JSON 的 SHA-256、首次回执及连续水位。原样重推返回 200、原 `receipt_id` 和 `received_at`，设 `replayed=true`。同一 ID 异载荷、改用另一个流或端点、同一流序号对应另一 ID，均返回 409。重启后使用同一账本恢复。首次收到超前事件时返回 `sequence_gap`，其 `expected_sequence_no` 为当前连续水位加一，`observed_sequence_no` 为本次序号。缺口未补齐时连续水位停在断点。

## 平面 B · 读取与恢复

基址为注册回调地址加 `/api/adapter/v1`。查询参数使用 `bypass_cache=true`，兼容 `1`。JSON 请求体用布尔 `true`。

| 端点 | 行为 |
| --- | --- |
| GET `/health` | 返回厂区、双版本、环境、完整七域能力矩阵及 `domains` 各端口就绪状态。 |
| GET `/snapshot?bypass_cache=true` | 返回业务视图及其一致性边界。全量验收与缺口恢复均读取未过滤的快照。 |
| POST `/revisions` | 传 `{"bypass_cache":true}`，可按订单或资源过滤。返回 `revisions` 的不透明字符串令牌，调用方按相等性比较。 |
| GET `/events?stream_id=mes&after_sequence_no=12` | 返回 `{"events":[{"route":"ingest/station-events","body":{...}}]}`。按序号升序，从 13 起逐页补拉。多来源时同时给出 `source_id`。每条正文为原始 Plane A 事件，可复用同一接收与幂等处理。 |
| POST `/push-once` | 可选，传 `{"receiver_url":"http://127.0.0.1:8900"}`，向指定接收端推送注册和真实记录。亦可向预先配置的目标持续推送。 |

读取前后核对所有权威业务版本。读取期间漂移时有界重读，或返回 409 `SNAPSHOT_DRIFT`。快照必填 `snapshot_id,plant_namespace,captured_at,as_of,consistency,event_watermarks,revisions`。`captured_at` 为采集时间，`as_of` 表示业务切面时间，`event_watermarks` 形如 `{"mes":12,"telemetry":30}`，只包含该切面已纳入的事件。`consistency` 可为 `revision_checked` 或 `unverified`。正式排程、Z3 检查、暂存和带外下发绑定所据 `snapshot_id`。不接受未经核验的切面作为正式派工依据。

内核从标准南向快照计算候选计划时，将原 `snapshot_id`、一致性等级和完整版本向量纳入计划。Z3 对原始快照与计划进行绑定校验，出具具有相同来源标识的证书。暂存与带外批准再次核对证书、计划及审批票据的绑定。此时可取得带新采集 ID 的现场快照，但其厂区与来源须一致，仍须为 `revision_checked`，且完整版本向量非空并与计划一致。任何漂移均需重新复核。

既有内核原生端口直接采集时使用 `native:` 加采集摘要作为内部追溯标识，一致性分类留空。该路径保留各原生端口原有的乐观锁与独立现场校验。`native:` 前缀本身不授予 `revision_checked`，适配器返回的 `unverified` 快照也不能据此升级为已核验快照。

当历史超出保留期，`/events` 返回 410。接收器在源与厂区匹配、强一致全量快照水位覆盖缺口时，保存快照并重建基线。每个未实收区间以 `snapshot_skips` 记录起止序号和 `snapshot_id`。原缺口记录保留恢复方式 `snapshot` 或 `replayed`。空页、普通网络错误及核验失败均保留开放缺口。模拟接收器以 `POST /api/mock/resume` 接受 `plant_namespace,source_id,stream_id`，以 `GET /api/mock/state` 展示水位和恢复情况。

## 快照中的业务事实

`plant` 包含厂区、时区、班次起点、时间范围和规划模型。每个 `resources[]` 成员有稳定资源 ID、角色和 `layout`，布局包括区域、工段、行列和合法上下游节点。所有拓扑引用闭合且方向互认。`processes.operations[]` 规定前序 DAG、时长、最短滞后、资源角色和能力要求。`sequence_setup`、连续批量边界和滑窗上限按工艺声明。

`orders[]` 包含订单数量和交期。`units[]` 的 `unit_kind` 取 `primary | subassembly`，`status` 取 `normal | hold | rework | repair | scrapped`。保留 `unit_id,order_id,route,attributes,options,parent_unit_id,current_position,position_revision`。位置未知可用 `null`，位置改变递增版本。工位位置引用资源，缓冲位置用 `kind,ref_id,lane_id,position_index` 指明唯一槽位。父件关系须闭合且无环。

`assemblies[]` 按父件与合装工序声明槽位 `slots[]`。每个槽位给出 `slot_id,quantity,compatible_types,bound_unit_ids`。替代件通过子件 `attributes.item_id` 匹配允许类型。绑定对象是目标父件的 `subassembly`。每个子件只能占一个槽位，所有槽位数量齐备且子件均为 `normal` 时 `kitting_ready=true`。[合装例](examples/assembly.json)

`buffers[]` 含 `buffer_id,kind,capacity,min_lag_s,upstream_ids,downstream_ids,resequence_policy,lanes`。种类为 `fifo_lane | random_access | soak_rack | multi_lane`。车道容量合计等于总容量，各道 `units[]` 按从 0 起的 `position_index` 递增，含 `unit_id,entered_at`。在库清单与单件位置相符。`allow_resequence=false` 时 `max_swap_window=0`。保留 `initial_occupancy,opening_occupants,occupants` 区分期初与当前占用。当期初队列只能从业务记录推导时，使用 `position_basis="logical_projection"`，允许车道单件的 `entered_at=null`。只有实际过站记录能确定入库时间，不能用班次起点代填。可选 `buffer_events` 表示已确认出入库。[混流例](examples/automotive.json)

### 物料净额与单次扣减

`materials.supplies[]` 按 `supply_id,item_id,warehouse_id,warehouse_kind,stock_uom` 区分供应。记录 `on_hand,reserved,blocked,issued_unconsumed,available,available_at,source_doc`，可附 `order_id,operation_id` 归属。`source_doc` 可追溯期初、库存、领料或采购来源。

* 源仓 `source` 的净可用量为 `max(0, on_hand + incoming_quantity - reserved - blocked)`。`incoming_quantity` 仅用于尚未收货的在途行，当行 `on_hand=0`。收货后只计实际入库量，且须从在途扣除已收部分。`available_at` 约束何时可供领用。适配器在 `reserved` 中计入计划范围外的有效占用。
* `wip` 和 `quarantine` 的 `available` 均为 0。隔离品不能参与供料。在制仓的 `issued_unconsumed` 不得超过 `max(0, on_hand - reserved - blocked)`。在途行不能核销需求，即使已到预计收货时间，也须等实物入账并确认领用后才能认领。每笔余额只按实物数量分配一次。
* `requirements[]` 必含 `demand_id,item_id,stock_uom,operation_id,allowed_warehouse_ids,gross_quantity,satisfied_quantity,quantity` 及订单或选装范围。默认只允许显式列出的源仓。仓库集合不扩充 WIP 实物余额。
* 需求侧按 `satisfied_quantity = consumed_quantity + sum(wip_claims[].quantity)` 和 `quantity = gross_quantity - satisfied_quantity` 对账。每条 `wip_claims[]` 以 `supply_id` 引用对应的 WIP 余额。物料、单位、订单和工序须相容，所有需求对同一余额的总认领不得超过 `issued_unconsumed`。已耗用单列于 `consumed_quantity`。南向负责上述净额，上层核对等式后直接使用 `available` 与 `quantity`。

`schedules[]` 表达正式分配，`executions[]` 表达 MES 派工及实绩。`telemetry[]` 为权威观测，`control[]` 为设备控制回读。只有确认实绩才能生成过站事件。仿真预测由独立命名空间承载。

## 受控写入、回读与恢复

`POST /commits` 传 `target,idempotency_key,expected_revisions,payload`，绑定所据强一致 `snapshot_id`。三个写目标 `schedule,execution,control` 分别接收 `allocations[]`、`executions[]` 或 `resource_ids,structured_text`。先查持久幂等账本，再在锁内核验完整写集与底层版本。相同键原包重试返回原回执，异载荷返回 409 `IDEMPOTENCY_CONFLICT`。过期版本返回 409 `STALE_REVISION`。

写前保留可恢复前像。通过独立读取验证写集、业务值与写后版本后返回 `receipt_id,target,before_revisions,after_revisions,compensation_token,replayed`。失败保留恢复信息并报告 `READBACK_MISMATCH`。网络超时使用同一键和原载荷重试。生产签批令牌仅在既有带外链路使用。

`POST /compensations` 传 `idempotency_key,target,receipt`。按成功写入的逆序恢复，对多域中途失败亦适用。适配器核对权威回读，发现人工修改时返回 409 `RECOVERY_REQUIRED` 和 `error.details.recovery_preview`。操作员审阅后将完整预览传回 `reviewed`，重新强读并核对当前版本后才恢复。重复补偿须幂等，恢复后再次独立读取。基线核验比较有效排程、派工、库存与在制占用、设备控制和未结事务。允许合法取消单据、审计留痕及递增版本，新的版本令牌仍须能由权威接口复核。

## 验收范围与证据

注册与健康均声明 `environment_mode=validation|production` 及 `declared_capabilities`。七行依次覆盖 `erp_order,capp_process,wms_inventory,aps_schedule,mes_execution,scada_telemetry,plc_control`。每行明确声明四个布尔字段 `read,write,version_conflict,compensate`。验收请求附 `X-IUOS-Validation-Probe: 1`。接收器在生产环境停止探测写。适配器独立拒绝含探测头的生产写。现场提交仍须走带外审批与 Saga。

| 关卡 | 观察依据 |
| --- | --- |
| 1. Schema | 版本、必填及空值、枚举、数量单位、整秒时区与日历。 |
| 2. 拓扑 | DAG、容量、工位连接、单件位置和合装引用、物料收支恒等式。 |
| 3. 事件 | 实际推送、同载荷重试、异载荷拒绝、乱序不倒退、缺口补拉和重启后的原始回执。 |
| 4. 快照 | 强一致切面、水位与业务版本。独立制造读取期间变更，确认重读或漂移冲突。 |
| 5. 提交 | 每个已声明可写域的正常写入、竞争写与旧版本拒绝、原包重试、键冲突、独立回读及失配保护。 |
| 6. 恢复 | 多域部分成功逆序补偿、外部修改与 reviewed 恢复、重启幂等、有效业务状态复核。 |

证书与看板列出 `commitment_notice`、七域 `capability_matrix` 和 `receiver_self_check,adapter_conformance,live_business_data_evidence,write_and_recovery_evidence`。矩阵状态为 `PASS | FAIL | NOT_SUPPORTED | NOT_TESTED`。已声明能力出现 `FAIL` 或 `NOT_TESTED` 时总结果为失败。六关通过仅承诺已声明能力的南向协议符合性，投产仍需联合集成、现场数据质量、性能和生产授权验收。`certificate_sha256` 用于核对证书内容。[证据与摘要复核](README.md)


## T2 内核接入

在内核 TOML 的 `[southbound]` 节配置 `adapter_url`，并用 `runtime.planning_model` 选择 `discrete_job_shop` 或 `flow_sequence`。内核向同一厂区和数据源请求未过滤的 `revision_checked` 切面。每次候选计划、正式校验、暂存、签批与写后回读都要求 `bypass_cache=true`。校验证书与票据保留候选计划的原始 `snapshot_id`。每步提交另行绑定当步最新的切面与写集版本，通过 `plan_snapshot_id` 关联原计划。资源样本有效期受工作站 `poll_stale_seconds` 约束。

参考桥通过可选字段传递正式规划输入。离散订单可携带 `process_id`、`process_version`、`process_parameters`、`item_id` 与 `priority`。资源可携带 `metrics`、`telemetry_required`、`unavailable_windows`，混流工位保留 `initial_setup` 与 `max_run`。缓冲区可提供 `intake_window_s` 与 `intake_limit`。班次若与实际墙钟绑定，应声明 `plant.wall_clock_bound=true`。混流单件以工序 ID 为键提供换型属性，缓冲连接按上下游工序映射。物料供应与需求采用协议规定的净额。当需求的源仓范围重叠且现有排程模型无法无损表达时，适配器须在正式规划前提供明确的分仓数量。

参考桥与内核在各自的环境中提供 `dispatch_key_env` 指定的私有密钥（至少 32 字节）。工作站完成独立校验、租约获取与一次性令牌消费后，Saga 对每个提交或补偿的请求签名。签名头为 `X-IUOS-Dispatch-Signature`。先对规范 JSON 对象求 SHA-256 十六进制摘要，对象含 `action`（`commit` 或 `compensate`）、`plant_namespace` 和完整请求正文 `request`。再用密钥对摘要的 ASCII 字节执行 HMAC-SHA256，输出十六进制签名。参考桥在生产环境中拒绝带 `X-IUOS-Validation-Probe: 1` 的验收写入。若响应丢失，工作站重发同一幂等键、正文和签名。若重启后的现场记录与账本无法证明提交结果，事务保留 `RECOVERY_REQUIRED` 供对账。签批结果返回步骤回执编号和版本，详细恢复凭据保存在工作站事务账本。

### Operation visits

An operation definition can have several execution instances. Operations, APS allocations,
MES executions and station events carry optional `operation_instance_id`, `unit_id`,
`visit_index` (positive integer, default 1), and `route_version` (default empty string).
The default instance ID is the operation ID for batch work and `operation_id/unit_id`
for unit work. Visits after the first append `#` followed by the visit index. Explicit
instance IDs remain stable through schedule, dispatch and MES reporting within an order.

A unit route preserves visit order and may revisit a physical operation. References can name
operation definitions or explicit instances. Optional `unit.operation_instances` supplies
one descriptor per route entry with its physical `operation_id` and optional identity
fields. A descriptor inherits its owning unit, occurrence number and unit `route_version`.

### Maximum inter-operation wait

An operation may declare `parameters.max_wait_s` as an integer greater than or equal to zero.
For each predecessor visit, the time from its completion to the successor's processing start
must be at most this many seconds. Zero requires an immediate handoff. The endpoints are inclusive.
The minimum delay on a bounded transfer is the greatest of the predecessor's and successor's declared
minimum lags and the connecting buffer's minimum dwell. Omit `max_wait_s` for an unbounded wait.
A wait limit applies to every incoming dependency. Effective limits use integer seconds in the plant
shift clock and preserve operation visit identity. A limit without an identifiable incoming transfer
cannot be certified. For a unit already in a buffer, supply the completed upstream execution so its
elapsed wait can be measured. The twin reports expired windows under disturbances.

### Physical unit isolation

A held or scrapped unit receives no new operation starts. A confirmed station or buffer position
reserves one concurrent slot until physical removal or release is reported. A running MES record can
identify the station when no position was reported. A full reserved buffer also blocks a transfer
with zero dwell. Existing starts and completions retain their original execution identities.

Only normal primary units can replace scrapped output. If an affected order has fewer normal primary
units than its requested quantity, planning reports an order shortfall with the scrapped unit IDs.
An entirely held scope can be verified as deferred and cannot be dispatched. Repair and rework require
a future routing capability and remain explicitly unsupported for scheduling.

### Material issue and warehouse confirmation

Each positive net demand draws integer quantities from identified source lots of the same item in
its allowed warehouses. A receipt is eligible at its arrival second. Optional order and operation
earmarks restrict which consumption events may draw from it. `consume_at` defaults to `start`
and accepts `end`. An order-scoped quantity covers the order, while an option-scoped quantity
applies to each matching unit.

The candidate records the lot, quantity, warehouse, operation instance and consumption second for
each claim. An unresolved competitive allocation across warehouses requires WMS confirmation.
Set the optional boolean `requires_warehouse_lock` on a demand or supply to require confirmation
for its claims. Setting it on `materials` or `plant` applies it to every active demand. Candidates
awaiting confirmation carry a `warehouse_lot_reservation` action and cannot be staged for dispatch.

### Static assembly bindings

Each slot binds distinct normal subassembly units of an allowed item type to one parent and marriage
operation. A bound child runs its own route. A predecessor on the parent route that represents bound
child work runs on that child once. An empty route identifies an already available component.

The parent may start the marriage after every bound child finishes and completes the required transfer.
The greatest applicable buffer dwell, operation minimum lag, and `transfer_lag_s` or `min_lag_s`
on the assembly or slot applies. Optional `max_wait_s` limits the elapsed seconds from child
completion to marriage start. Both timing bounds include equality.

A slot may set `binding_policy` to `locked` or `rebindable`, overriding the assembly policy.
Existing bindings default to locked. An empty slot without a policy can draw a normal, compatible
subassembly from the unowned pool. Before marriage starts, a rebindable slot can propose a replacement
for a held or scrapped child. Each component can occupy one slot. A locked or started marriage with an
unavailable child reports `component_shortage`. Proposed bindings appear in `assembly_rebindings` and
block dispatch. After the plant records the new ownership and slot membership, replan from a fresh
`revision_checked` snapshot to obtain a dispatchable schedule.
