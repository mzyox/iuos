# T1 南向协议 v1.1 冻结验收

本页描述 T1 的验收范围和复现条件。本次公开源码未重跑真实工业栈。T1 覆盖协议、套件、验证发数器与参考桥。对外报文的 `protocol_version` 和 `schema_version` 均为字符串 `"1.0"`。T2 汇聚服务、T3 预演引擎及 T4 工作台按总体计划另行验收。

| P0 | 实现和独立复核入口 |
| --- | --- |
| 1 · 事件 | [接收器账本](southbound_kit/mock_receiver/journal.py)和[断点恢复](southbound_kit/mock_receiver/resume.py)实现原回执重放、全序、水位、缺口及迟到保护。[契约](tests/contract/test_southbound_journal.py)覆盖实际进程退出及重启，也覆盖保留窗口外的快照恢复。 |
| 2 · 快照 | [原生桥](southbound_bridge/service.py)交叉核验两次读取，登记正式可用的快照。[审批绑定契约](tests/contract/test_snapshot_approval_binding.py)覆盖原始切面、复核、审批和持久化。 |
| 3 · 库存 | [原生投影](southbound_bridge/stock.py)按来源仓、工单与工序分摊，[上层](southbound_kit/mock_receiver/physical.py)仅对账。[真实库存夹具](tests/integration/southbound_material_fixture.py)用两件采购、一件收货、一件转入 WIP 核对未收与已领净额。 |
| 4 · 单件、合装和缓冲 | [机器规范](southbound_kit/schemas/protocol_v1.json)、[多车道混流](southbound_kit/examples/automotive.json)和[分装合装](southbound_kit/examples/assembly.json)定义位置、槽位、兼容类型及齐套判定。原生数据缺少期初进入时间时会明确标记。 |
| 5 · 命名与错误 | [协议](southbound_kit/PROTOCOL_V1.md)规定双平面、版本、动作、整数单位、未知字段策略和结构化错误；[契约](tests/contract/test_southbound_schema.py)核验机器规范与样例。 |
| 6 · 六关 | [执行器](southbound_kit/mock_receiver/runner.py)分别采集结构、拓扑、事件、读取期变更、竞争写和逆序恢复证据。失败关卡保留原因。 |
| 7 · 能力和证据 | [证书生成器](southbound_kit/mock_receiver/evidence.py)覆盖七域四列及四类独立证据。[证书契约](tests/contract/test_southbound_certificate.py)验证漏测声明能力时拒绝签发。浏览器展示相同报告。 |
| 8 · 生产隔离 | [接收器](southbound_kit/mock_receiver/probe_io.py)在写探测前重新核对环境。[桥](southbound_bridge/server.py)独立拦截生产探测；隔离验证写还须符合本机验证端口、专用工单和限定模板。 |
| 9 · 恢复 | [事务验收](southbound_kit/mock_receiver/transaction.py)核对写后回读、逆序、重复补偿、过期审阅、有效业务状态及未结事务。[现场见证](tests/integration/southbound_witness.py)独立制造工单变更、读回差异并重开桥账本。 |
| 10 · 双源 | [确定性发数器](tests/fakes/automotive_emitter/README.md)在独立命名空间验证七类工况。[双场景原生测试](tests/integration/test_native_southbound_conformance.py)对四产品验证栈运行真实单据操作，单独比较业务基线和未缓存状态接口耗时。 |

## 重现

先按[根目录说明](README.md)准备环境。仅在已授权、另行制备的本机独占四产品验证栈上，从仓库根目录执行。测试会写入真实服务，须先记录业务基线，结束后核对撤销结果和残留。ERPNext 可合法保留取消单据及其审计链。汽车遥测来自验证栈专属 FUXA 原生虚拟传感标签，离散场景使用 FUXA 与隔离虚拟 OpenPLC 的读回。

```powershell
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $py scripts/export_southbound_kit.py
$env:IUOS_RUN_SOUTHBOUND_CONFORMANCE = '1'
try { & $py scripts/verify.py } finally { Remove-Item Env:IUOS_RUN_SOUTHBOUND_CONFORMANCE }
```

导出脚本在 `.tmp/dist/` 本地生成 v1 和 v1.1 两份 ZIP，源码发布不含归档。验证脚本的外部解压测试在空 `PYTHONPATH`、禁用 site-packages 的环境运行 CLI 与 HTTP 看板。运行证书、有效业务基线及耗时分别保存在 `.tmp/southbound-conformance/plant.default.{automotive,discrete}.certificate.json` 和同名的 `.json`。只有本次运行通过且证书摘要、能力声明和独立原生读回均匹配时，该次验收才成立。性能记录为当次未缓存请求实测值，T4 的 P95 门禁仍须独立测量。
