---
name: process-kitting-scheduling
description: 当多道工序汇合、固化静置或分阶段齐套影响排程，或设备过温需要改派时使用。
---

# 汇合工艺与分阶段齐套排程

1. 用 `mcp__iuos__iuos_snapshot` 核实厂区、班次起点、工单交期、已提交的工艺版本及各工序的领料点。逐项列出前序、所需能力、可用工位、停机窗和分批到料时间。核对受控仓余额与外部工单预留；隔离仓库存不能用于齐套，已开工领料不能再次扣减。
2. 用 `mcp__iuos__iuos_diagnose` 检查 `allocation_faults` 和缺料证据。发现过温、停机、告警或遥测过期时，核对受影响的未开工工序及健康备用机的能力。记录已完工与执行中工序的实际时间、工位和资源，保留原始过站记录。
3. 用 `mcp__iuos__iuos_plan_schedule` 为同一范围整组求解。首次保留硬交期；调查缺料时传入 `diagnose_thresholds=true`。滚动重排使用带时区的整秒 `as_of`，核对已完工实绩、执行中占机及待开工改道。
   - 若为 `INFEASIBLE`，从 `material_shortages` 引用物料、缺口、受阻工单和下一批到货；结合 `infeasibility_explanation.sufficient_conflict_set` 解释哪些约束一起导致无解。对 `critical_thresholds` 中的 `exact` 临界值说明只放宽了哪张工单的交期、其余哪些输入固定。`unreachable` 或 `inconclusive` 要如实报告。
   - 仅经授权才以 `allow_tardiness=true` 探测软交期。报告逐单 `tardiness_s`、权重与加权 `total_tardiness_s`，将探测方案留在核验阶段。实际收货入库后读取新快照，按原硬交期重新求解。
4. 用 `mcp__iuos__iuos_verify_plan` 对可行方案独立核验。对照现场约束检查 `covered_constraints` 中的 `operation_dag`、`precedence`、`min_lag`、`time_phased_material` 与有停机窗时的 `unavailable_windows`。汇合开工不得早于所有前序的最晚完工；终检开工不得早于灌封完工加工艺规定的静置秒数。核对每个领料时点的净可用量。覆盖缺失、反例或求解未定均停止派工。
   - 现场过站由授权工位提交。汇合前序尚未全部完工时，等待 MES 确认实绩；遇到 409 要核对缺失前序。重复上报相同事件使用原事件号，核对回读后再重排。
   - 需下发 PLC 程序时启用 `include_plc_codegen=true`。核对 `st_proof_model`、工艺常量与联锁证明，检查每台 `standby_resources` 设备的程序恒置 `StartCycle := FALSE`。过温机的历史完工记录可以保留；后续运行指令必须排除该机。证明只覆盖所列程序与输入假设，现场联锁仍须独立有效。
5. 先区分生产批成员、物料认领和预留回读。存在 `pending_external_actions` 或 `assembly_rebindings` 时，列明库存预留、合装绑定及关联实例。交工作站批准前置动作，回读后重新取快照、求解、独立验证，再由工作站二次批准。前置票据不授予派工权限。
   - 对无需前置动作的原候选，仅在明确请求、`dispatch_executable=true`、`verified=true`、`UNSAT` 与证书均齐备时，用 `mcp__iuos__iuos_stage_dispatch` 提交同一 `plan_id` 和 `cert_id` 暂存审批票据。版本变化就重新取快照并核验。向操作员展示改派、静置、交期和待命设备，请其在工作台带外决定。
6. 用 `mcp__iuos__iuos_approval_status` 查询该票据；仅当状态为 `committed` 且有相应的写后回读证据时报告下发成功。如回滚或需恢复，列出受影响的 APS、MES、PLC 步骤，按故障恢复 SOP 处理。
