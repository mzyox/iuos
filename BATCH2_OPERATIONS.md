# 第二批受控验收与操作说明

## 适用范围

当前入口只接受可信宿主明确注入的能力。默认配置继续关闭前置写入和状态机部署。配置厂区不等于完成写入、回读和恢复验收。不得从通用测试结果推断生产厂区可用。人员签批只支持既有 HMAC 流程。要求 Ed25519 或其他签批策略的厂区必须停止启用。

## 状态与升级

先备份完整状态目录。运行 python scripts/build_ring0.py 可在独立目录离线构建，校验持久化接口后原子替换默认 DLL。若 Windows 拒绝替换，请关闭持有该文件的工作台后重试。内核在打开历史库前会用临时实例检查 state.bind 和 state.ack。在独立目录、原 Windows 账号和匹配的 Ring‑0 DLL 上验证读取，再安排停机切换。运行中的桌面程序可能锁定原 DLL，验证脚本会另行构建。不要混用旧版 DLL 和新版持久化格式。

SQLite 每个状态目录只有一个持有者。旧历史须先逐条核对审计链和票据摘要。升级写入 user_version 1，主库内保存密封状态，旁边的 .ring0.dpapi 文件由 Windows 用户保护。租约和一次性凭据在持久化确认后生效，重启不恢复活跃租约。迁移或写盘中断、密钥丢失、时钟倒退、摘要不符均先隔离。不要删除密钥文件、清空 WAL 或重新初始化以跳过失败。整套数据库和可信状态一起恢复到合法旧版本超出本地检测范围。

GET /api/v1/reconciliation 列出待核实事务、范围、步骤和未知结果。查询不调用写端口。启动不自动重试或补偿。未知提交先按原意图查权威账本，再由操作员复核并签新的恢复票。无权威证据时维持隔离。

## 两票工作站

可信宿主在开始服务前调用 iuos.app.prerequisite_station.WorkstationSource.attach(runtime)。传入的采集器必须提供绕过缓存的 v1.1 完整切面和明确的批次、父槽映射。能力回调应将实时声明与当前厂区和来源的独立验收记录取交集。采集器应返回完整的订单分区切面。可并存互不重叠的留存认领，每份派工切面的订单集须恰好对应一张已提交的前置票。跨分区、部分重叠或多张认领一律拒绝。通过跨参与方两次采集一致性检查后，重解只认回读明确的整批库存和合装归属。受控接入需要部署站点事务服务和可信网关，仓库测试中的克隆网关仅用于验收。

操作员在内核所在主机运行下列命令。每次通过隐藏输入读取工作站凭据，命令行中只出现业务参数。决定前须核对厂区、票号、对象、有效期、摘要和动作。按提示输入 APPROVE 或 REJECT 和完整摘要。不要将凭据交给 DSH、浏览器、聊天或报表。

```text
python scripts/operator_station.py --port PORT prepare PLAN_ID CERT_ID OWNER RETAIN_UNTIL_UNIX
python scripts/operator_station.py --port PORT decide APPROVAL_A OPERATOR
python scripts/operator_station.py --port PORT dispatch APPROVAL_A
python scripts/operator_station.py --port PORT decide APPROVAL_B OPERATOR
python scripts/operator_station.py --port PORT alerts
python scripts/operator_station.py --port PORT recover TX_ID
python scripts/operator_station.py --port PORT decide RECOVERY_APPROVAL OPERATOR
```

A 只授权预留和合装。离散模型通过可信宿主传入 include_plc_codegen=True 可请求带程序的二次派工，A 记录请求及源证书，B 在新切面重新生成、验证并绑定程序与设备版本。混流模型继续拒绝 PLC。B 必须另取已核对版本的新切面，重新求解并通过独立校验。B 拒绝、过期或求解失败时保留已落实的前置事实，alerts 显示责任人和截止时间。到期不会自动释放。出现新实绩、消耗、转仓、他人改动或证据缺失时须人工对账。已提交的前置事务不能用普通恢复命令强行取消。

## v1.1 隔离验证与签收范围

隔离工作站在进程内用 `southbound_bridge.prerequisite_link.validation_link` 绑定一个厂区、一个来源和一组受信端口。它只侦听本机随机端口。每次 HTTP 提交或补偿都要匹配工作站刚签发的一次性请求，外部客户端无法通过健康声明获得写权限。宿主、适配器和本机进程边界内的代码均须受信。常规原生桥及生产配置维持只读。

设置 `IUOS_RUN_ISOLATED_PREREQ_STATION=1` 后运行 `scripts/verify.py` 会在一次性 ERP 克隆上分别验证库存预留、合装绑定和两者组合。首轮探测只用测试夹具的验证授权。已提交但丢失应答的事务必须经重启、权威账本对账、独立恢复票、逆序补偿及回读。第二轮批准要求同一会话的逐目标实测见证和当前就绪状态同时成立。资格随验证会话结束失效。`.tmp/qualification/` 下的记录用于审计，不能导入其他厂区或生产环境作为授权。

同时设置 `IUOS_RUN_NATIVE_MACHINE=1` 才会追加离散模型的两票全链验证。运行前须确认专用验证栈空闲，并与其他容器验收错峰。若预检显示存在其他任务或观测不一致，应等待其复原后再次预检，保留既有工单和审计记录。

## 状态机和报告

离散厂区可通过 control_machine.specs 指定完整共享控制器映射。只允许从识别并复编一致的运行中空闲基线切换。证书约束实际程序、编译包、时基、假设和逐性质证明。扫描周期固定为 20 ms，定时器采用内联非保持语义。部署验收只允许隔离验证栈的被动采样。模型证明受界 k 限制，不替代 IEC 61508 或 ISO 13849 功能安全评审。

GET /api/v1/state?reports=1 与 iuos_diagnose 的 reports 查询只读取会话报告。最多保存 128 条，过期比较基于已采集切面。原审批轮询保留到期处理。只有明确调用已有 What-If POST 才会计算新场景。松弛范围由宿主为指定快照登记。报告不可用于下发。
