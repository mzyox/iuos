---
name: fault-recovery
description: 诊断设备过热或停机，决定是否安全改派，并为未完成的 Saga 事务暂存恢复审批。
---

# 设备故障与恢复

1. 调用 `mcp__iuos__iuos_snapshot` 获取受影响设备的 SCADA 遥测、相关工单和执行状态。以实时过热或停机状态判定设备不可用。
2. 调用 `mcp__iuos__iuos_diagnose` 确定受影响工序、版本漂移和替代资源能力。若发现既有审批异常，对已知的 `approval_id` 调用 `mcp__iuos__iuos_approval_status`，并用 `mcp__iuos__iuos_audit_trace` 核对 Ring-0 审计链及可用的事务证据。
3. 按诊断结果处理。
   - **仅检查、冷却或维护**。报告故障、停机状态和受影响工序，等待现场人员处理。禁止强制派工、复位设备或绕过联锁。
   - **需要安全改派**。对受影响工单调用 `mcp__iuos__iuos_plan_schedule`，使用合格且可用的替代资源。调用 `mcp__iuos__iuos_verify_plan` 校验候选方案，需要 PLC 更新时启用 `include_plc_codegen`。仅在 `UNSAT` 且取得 `cert_id` 后，用相应的 `plan_id` 和 `cert_id` 调用 `mcp__iuos__iuos_stage_dispatch`。无可行方案或证书时报告原因并停止。
   - **存在待恢复的 Saga 事务**。根据已有证据确认 `tx_id`，调用 `mcp__iuos__iuos_stage_recovery` 暂存恢复票据并说明原因。无法确认事务时报告证据缺口。
   - **恢复遇到版本冲突**。现场 PLC 项目哈希与事务回执不符时，可用 `reconcile_control=true` 暂存对账审批。遇到 APS 或 MES 旧回执缺少写入证据时，使用 `reconcile_records=true`。报告审批中列出的设备、程序或记录，以及恢复后状态。现场版本变化需重新暂存。
4. 每次暂存后报告待审操作和 `approval_id`，请操作员在 IUOS 审批面板审阅并带外批准。操作员处理后用 `mcp__iuos__iuos_approval_status` 查询对应票据。仅在对应目标 `committed` 且各目标读回齐全时报告该步骤写入成功。若为 `rolled_back`，按票据回报回滚状态及可用回执。若为 `recovery_required`，报告尚待恢复的事务及已有证据。
5. 库存预留或合装绑定部分成功时，逐项核对外部状态，交带外工作站审批条件恢复。未知结果不得重发。拒绝、超时或二次票过期不授权自行释放预留，应告知责任人与保留期限。禁止直接调用 REST、索取工作站凭据或转述私钥、补偿令牌。
