---
name: shift-scheduling
description: 为单个或多个工单制定班次排程，完成安全校验、派工暂存与带外审批跟踪。
---

# 班次排程

1. 每次先调用 `mcp__iuos__iuos_snapshot`。从 `planning` 和订单、资源、派工、实绩核对班次起点、时区、交期、在制缓冲、分批到料和来源单据。共享工段、缓冲和换型的工单按整班处理。保留已完工和执行中的实绩。
2. 调用 `mcp__iuos__iuos_diagnose` 查看版本漂移、资源能力和设备状态。结合 `material_shortages` 中的受阻订单和下一批到货说明缺口，已领用数量已计入余额。
3. 调用 `mcp__iuos__iuos_plan_schedule`，使用 `order_ids` 指定范围，`horizon_s` 使用从班次起点计算的秒数。滚动重排传带 UTC 偏移的整秒 `as_of`。默认自动选择策略，若指定 `strategy` 后有未覆盖约束，列明类型和触发对象并停止。
   - 临时停机通过 `ad_hoc_unavailable_windows` 逐项传入 `resource_id`、`starts_at`、`ends_at` 和 `reason`。只适用于本次方案，不修改源系统。
   - 若返回 `INFEASIBLE`，结合 `infeasibility_explanation.sufficient_conflict_set` 和缺料账本解释充分冲突集，不承诺最小。需要临界时刻可用相同参数加 `diagnose_thresholds=true`，引用 `critical_thresholds` 的固定前提、耗时上界和可行性边界。若为 `UNKNOWN`，报告求解未定。两种情况均停止派工。
   - 默认严守交期。只有用户明确允许拖期才传 `allow_tardiness=true`，优先最小化加权总拖期秒数。逐单列出拖期和总量，区分可行解与已证明最优解。
4. 用可行方案的 `plan_id` 调用 `mcp__iuos__iuos_verify_plan`。只有明确要求且已接入控制端时才启用 `include_plc_codegen`。核对策略和约束覆盖清单。仅在 `verified=true`、Z3 返回 `UNSAT` 且取得 `cert_id` 后继续，否则报告违规和反例。
   - 启用 PLC 时向审批人展示 `st_proof_model`、项目资源、待命设备和 ST 哈希。每次扫描假设 `MachineReady` 真实反映就绪、`SafetyInterlockOk` 真实反映联锁放行、`EmergencyStopN` 真实反映急停已解除。模型在受控 ST 子集中逐个布尔输入组合排除反例；待命设备在任何组合下均不能置位 `StartCycle`。传感器接线、输入新鲜度、编译器和机械安全需独立验证。
   - 设备停机、过温、告警与过期由 FUXA 读入。工序开完工以 ERPNext 已确认的 Job Card 或派工实绩为准。过站事件由具备权限的工位客户端提交 MES；重试沿用原事件号，冲突后核对工位、前序与齐套，再按 MES 读回的实绩滚动排程。
5. 仅在收到明确派工请求、原候选 `dispatch_executable=true` 且无待处理前置动作、重绑或二次批准时，用同一方案的 `plan_id`、`cert_id` 和理由调用 `mcp__iuos__iuos_stage_dispatch`。如版本冲突，从快照重新开始。
6. 报告 `approval_id`、临时停机理由和拖期影响，请操作员在 IUOS 审批面板带外确认。
7. 调用 `mcp__iuos__iuos_approval_status` 查询同一票据。仅在派工票 `committed` 且目标回读齐全时报告下发成功并列出回读回执。`pending` 时等待，其余状态据实报告原因。
   - 若为 `recovery_required`，转入 `fault-recovery` 流程，按 WAL 中待恢复的步骤预览 PLC 项目哈希、运行态及 APS/MES 行级差异。请操作员带外复核并二次批准。审批期间发生新改动须重新预览。

## 仅读取既有结果

查询历史报告时跳过上面的排程流程。调用 `mcp__iuos__iuos_diagnose`，传 `{"reports":{"limit":8,"offset":0}}`，按需追加 `plant_namespace`、`snapshot_id`、`order_id`、`plan_id`、`run_id`、`report_id`、`stale`。从 `next_offset` 翻页。旧会话不支持该参数、报告已淘汰或历史基线缺失时说明证据不足，禁止自动重算。

核对报告版本、订单范围、陈旧标记及每阶段目标值和界。处方列明调整对象、授权域与证明级别，未证最小时不得声称最小。鲁棒性列明配对样本完成数、总数、截尾和预算状态。所有报告只读，报告中的标识和场景证书不授予派工资格。
