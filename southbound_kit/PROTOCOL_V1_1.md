# 南向通用工业接入协议 v1.1

本版在 [v1](PROTOCOL_V1.md) 上增加显式拓扑、按厂区和目标协商的能力与两种前置动作。
[完整 Schema](schemas/protocol_v1_1.json) 的 x-routes 指定每条 HTTP 路由对应的请求和应答。
计量、时钟、编码、错误信封、事件序号、幂等摘要与回读规则沿用 v1。所有带版本的报文同时使用
`protocol_version="1.1"` 和 `schema_version="1.1"`，由已协商的路径选择 Schema。

## 独立校验

在解压目录执行下列命令。只需要 Python 3.11 或以上的标准库，校验失败退出码为 1。

```sh
python -S -m mock_receiver.protocol 1.1 snapshot examples/v1_1/hybrid.json
python -S -m mock_receiver.protocol 1.1 commit examples/v1_1/inventory_reservation.json
python -S -m mock_receiver.protocol 1.1 commit examples/v1_1/assembly_binding.json
python -S -m mock_receiver.protocol 1.0 snapshot examples/automotive.json
```

离线校验默认拒绝未知结构字段。动态键映射按 Schema 的键和值约束校验。
`python -m mock_receiver serve` 和 `verify` 保留 v1 联调及原六关，操作见 [README](README.md)。
v1.1 的离线校验只见证契约，不能证明真实目标已写入、回读或恢复。

## 版本与能力

A 面基址为 `/api/southbound/v1.1/`，B 面为 `/api/adapter/v1.1/`。
双方提供各自最高支持版本，1.1 同时支持 1.0。使用
`mock_receiver.validation.negotiate(client_version, server_version, planning_model, requires_v1_1=False)`
选择共同版本。旧对旧、旧对新、新对旧均可交换原生 1.0 数据，新对新选 1.1。
遇到未知版本、未知模型或需要新版的切面而对端只支持 1.0 时拒绝。混合厂区
`hybrid_plant` 必须使用 1.1。其他模型只要涉及新版拓扑、实批预留或绑定也须指定
`requires_v1_1=True`。适配器必须在旧路由明确返回 UNSUPPORTED_CAPABILITY，
不得删除字段、变更版本号、把混合厂区当成离散厂区或在校验失败后尝试低版本。
调用 `validate_wire(version, name, payload)` 时 version 取自协商结果。

以 B 面 GET health 为准。顶层 `plant_namespace` 限定厂区，可选 `source_id` 标识数据源，健康及快照均可声明，省略时取厂区标识。`planning_models` 声明可读模型。
`target_capabilities` 按 target 唯一，五个布尔字段 read、write、readback、compensate、ready
分别声明可读、能写、能独立回读、能条件补偿及当前就绪。目标包括 schedule、execution、
control、inventory_reservation 和 assembly_binding。未列出即未启用。A 面注册及历史七域声明
不能替目标授予写权限。调用 `ready_for(health, plant_namespace, targets)` 要求所需目标
非空、全部存在且五项皆真。仅能读混合拓扑、只能写一个前置目标时，依赖另一目标的候选仍限 L4。
即使能力齐全，仍需核验授权、目标版本和同一厂区同一目标的写入、独立回读与恢复实证才能签 L5。

## 拓扑和可追溯身份

[混合切面样例](examples/v1_1/hybrid.json) 的 topology 中四个数组均必填。混合模型须有两种工段。
普通模型可省略 topology 并保留 v1 数据形态。新版采用并行容量，班次配额独立计量。
每件的 operation_instances 与路线逐项对应，显式给出 operation_id、unit_id、
operation_instance_id、visit_index、route_version，访问实例 ID 在切面内唯一。
排程和实绩加上 order_id、segment_id，槽和批有分配时携带 slot_id、batch_id。

* slots 用 resource_id 指向父设备，各槽具有稳定唯一 slot_id，可声明 initial_setup。
  设备一旦声明槽，数量须等于 capacity。工位 current_position.slot_id 与父设备匹配。
  缓冲 lane_id 不可替代设备槽。每槽独立维护历史、半开互斥区间、换型和连产次序。
  整机停机覆盖全部槽，局部停机只影响指定槽。`topology.slots[].unavailable_windows`
  为可选的半开区间数组，每项为 `[开始时间, 结束时间]`，均使用带 UTC 偏移的 ISO 8601 整秒。
  按绝对时刻比较，结束必须晚于开始。省略与空数组等价，均表示该槽没有额外停机。
  槽停机与父设备停机取并集。锁定实绩不可移槽，未知历史不得编造。
  仅在单段混流且 `consistency=revision_checked` 时，可在槽上附非空 `reservations` 数组。
  每项必须提供全局唯一的 `reservation_id`、权威实物 `unit_id`、`revision`、`effect`、
  含时区整秒的半开区间 `[starts_at, ends_at)`。版本须等于 `revisions["slot_reservation:" + reservation_id]`。
  跨班窗口保留原始时间。同一槽或同一实物的预留不得重叠。局部预留不占其他槽。
  `capacity_only` 仅适用于不在本班单件表中的外部非加工占用，阻挡换型和加工，
  不产生换型历史或生产配额扣减，不允许提供 `execution_id`。生产性预留不得降格为这种占用。
  `mes_window` 必须引用本快照的 `execution_id`，槽、父设备、单件、实际开工及实际完工
  （在制时为完全一致的批准起止窗）均须相符。由对应实绩承担占用、换型和配额，预留不重复计数。
  以上是读取证据，不提供新增、释放预留或派工的写入权限。未声明预留时省略整个字段。
* batches 每个 batch_id 明确设备、stock_uom、配方族和非空成员实例集，成员互斥。
  整批成形后成员与配方冻结。逐件独立进出的静置架不属于生产批。
* segments 用 segment_id 标识 flow_sequence 或 discrete_job_shop 工段。每次访问恰属一段。
  末工段开工按 (start_s, unit_id, operation_instance_id) 全局排序以计选装滑窗。
  每槽局部加工次序不可跨槽合并。K2 稳定性保持原工段全局排名与同秒规则。
* handoffs 用 handoff_id 引用上下游访问和唯一追踪 lot_id，跨段相邻访问必须显式交接。
  每笔交接绑定 material_id、stock_uom、buffer_id、transfer_s（转移时长）和 available_s
  （班次内可用秒）。output_quantity、quantity、input_quantity 必须是相等的正整数。
  可用时刻不得早于上游完成加转移时长。排程验证还须核算缓冲初始量、流入流出和终量，
  以及工艺完成、共用资源和批成员实绩。离线输入校验不替代求解、独验或孪生预演。

## 两种前置动作

POST commits 在原信封上为两个新增目标要求 plant_namespace。expected_revisions 使用带域前缀的
逐对象版本，须覆盖所涉订单、库存批、父槽及受影响子件。空映射拒绝。版本键按对象取 `order:{order_id}`、`inventory:{warehouse_id}/{material_id}/{lot_id}`、
`assembly:{operation_instance_id}/{slot_id}` 和新旧子件的 `unit:{unit_id}`。新目标回执、
补偿及补偿结果均须标识同一厂区和目标。幂等键同键异载荷拒绝，超时先按原意图对账。
独立 GET snapshot 的 inventory_reservations 和 assembly_bindings 返回原 value 与逐对象 revision，
另含预留行 ID 和余量，或合装实绩锁。字段缺失不能推断动作已落实。

* warehouse_lot_reservation 映射为 [inventory_reservation](examples/v1_1/inventory_reservation.json)。
  明确工单原料行、需求、访问、物料、仓、实际批号、库存单位和正整数数量。仅允许已入账实批。
  供应编号不可推断为批号。多仓或拆批逐行授权和回读，禁止改批和用部分成功代表全额成功。
  非整数单位须先无损换算，否则拒绝。已有匹配预留按归属核对复用。
* assembly_rebinding 映射为 [assembly_binding](examples/v1_1/assembly_binding.json)。
  unit_id 代表父件，slot_id 为该次父访问的合装槽。未绑定时 previous_child_unit_id 为空且
  binding_policy 为 unbound。软绑定须指明原子件及 soft。禁止强绑定、实绩锁、同件自绑和成环。
  事务内锁定父槽和全部受影响子件，验证兼容族、数量与子件唯一归属。

工作站票 A 仅批准前置动作，先预留后合装。各步写前持久化意图，写后独立回读。
失败按逆序条件补偿，已耗用或出现外部修改时转人工恢复。票 A 终止后重新强读
revision_checked 切面，完整重解并复验。仍有待办则重新申请票 A，只有待办清零且可派工时
才可用新计划、证书及摘要申请票 B。协议校验不执行外写。

## 整批设备的秒级读契约

单一离散段可为 topology.batches 中的封闭生产批声明 cycle。已声明的批成员各代表一件，
stock_uom 为 ea，全部使用同一工艺族。每张工单对应一个主件，首个访问进入指定批，
后续访问按工艺顺序使用唯一合格设备。处理普通冷却架的规则保持独立。

* membership_sha256 由批号、父设备、库存单位、配方族、按 ID 排序的成员数组组成的 JSON
  数组计算，采用 UTF-8 紧凑编码和 SHA-256。它用于识别切面内不一致，不能替代权威系统的版本和审计。
* min_load 与 max_load 对所有批生效，末批也须满足。已封闭的成员不能再拆分、追加或换族。
* 时间相对 shift_start，以秒计。load_windows_s 和 unload_windows_s 的各个半开区间必须能完整
  容纳一次装载或卸载。父设备从 load_start_s 至 release_s 持续占用，含等待卸料时间。
  handling_resource_id 单独占用两个区间 [load_start_s, load_end_s) 和 [unload_start_s, release_s)。
* load_end_s 等于 start_s，全部成员共享 [start_s, end_s) 加工区间。
  load_s、process_s、unload_s 分别为三个阶段的正整数时长。后续必须等到卸载释放，
  工艺最短转运和最长等待均从 end_s 起计。批次处在路线末端时，以 release_s 计交付。
* actual 按 load_start_s、load_end_s、start_s、end_s、unload_start_s、release_s 保存不可变前缀。
  formed 无实绩，loading 固定第一项，running 固定前三项或加工完毕待卸时的前四项，
  unloading 固定前五项，completed 固定全部。failed 可读但不会重启。部分装载缺少封闭成员证据、
  同批另有未配对的执行单、共享占用无法核实时拒绝求解。带实绩的批须与 as_of 一致。
* 本切面只提供 L4 分析。没有 APS 与 MES 的整批落账、独立回读和复原见证时，禁止据此正式派工。
