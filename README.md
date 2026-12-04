# IUOS

**An Open-Source Industrial Scheduling and Verification Kernel**

`CP-SAT Scheduling` · `Independent Z3 Verification` · `Digital Twin Simulation` · `Human-Approved Execution`

面向制造业的开源工业排产与验证内核。IUOS 将生产订单、工艺约束、物料供应与设备状态统一建模，通过 OR-Tools CP-SAT 生成候选计划，使用独立的 Z3 模型验证约束，并支持数字孪生预演、带外人工审批、受控下发与异常恢复。

AI 可以参与分析与排程，但最终执行权由受控审批机制管理。

---

## 核心功能

- **排产求解引擎**：基于 OR-Tools CP-SAT，支持离散作业车间、混流产线（含多容量并行槽）、封闭批处理与混合拓扑联合求解，覆盖滚动重排稳定性、冻结窗、多仓供料、合装齐套与返修重入等约束。
- **独立形式化校验**：Z3 直接读取权威图模型证伪候选计划，配合输入保真摘要与约束覆盖登记避免已登记约束静默丢失；支持基于白名单的约束松弛处方搜索，以及 IEC 61131-3 PLC 状态机有界模型检测（BMC）。
- **数字孪生与预演**：内置离散事件物理仿真，支持热态实时镜像、任意整秒回放、双轨方案对比（What-If）与配对抽样鲁棒性分析。
- **带外审批与微内核保护**：智能体仅通过 8 个受控 MCP 工具读取与暂存；经内核执行的派工与恢复事务采用带外人工审批与两票制，由 Rust Ring-0 微内核（租约、一次性令牌、SHA-256 审计链、DPAPI 持久化）与 Saga WAL 逆序补偿保护。
- **南向协议与工业集成**：提供零依赖纯标准库南向双平面协议套件（v1 / v1.1）及参考适配桥，支持通过 Docker Compose 编排对接 ERPNext、frePPLe、FUXA SCADA 与 OpenPLC，内置汽车混流、离散机加、锂电模组等合成场景。

---

## 系统架构

```mermaid
flowchart TB
    subgraph UI["工作台与智能体"]
        WB["Windows 工作台 (WebView2 + 原生 TS)\nLive · Replay · What-If · 带外审批"]
        CLI["操作员终端 (operator_station.py)\n两票制 / 告警 / 恢复"]
        AI["AI 智能体 (dsh/)\n8 个受控 MCP 工具"]
    end

    subgraph KERNEL["内核与微内核 (kernel/iuos + crates/iuos-ring0)"]
        API["Application API (HTTP / SSE / MCP)"]
        SOLVE["CP-SAT 排产求解"]
        VERIFY["Z3 独立校验与 PLC BMC"]
        APPROVAL["审批与事务协调器"]
        RING0["Rust Ring-0 微内核"]
        SAGA["Saga WAL 事务引擎"]
    end

    subgraph TWIN["数字孪生 (twin_hub/)"]
        SIM["实时汇聚 · 整秒回放 · 离散事件双轨仿真"]
    end

    subgraph SB["南向协议与工业软件"]
        PROTO["南向双平面协议 v1 / v1.1 (southbound_kit + southbound_bridge)"]
        STACK["ERPNext (+ iuos_mes) · frePPLe · FUXA SCADA · OpenPLC"]
    end

    WB --> API
    CLI --> API
    AI --> API
    API --> SOLVE & VERIFY & APPROVAL
    APPROVAL --> RING0 & SAGA
    API <--> SIM
    SOLVE & VERIFY & SAGA & SIM <--> PROTO
    PROTO <==> STACK
```

---

## 目录结构

```text
kernel/iuos/         排产引擎、Z3 校验、PLC BMC、两票审批、Saga、HTTP/MCP 与适配器
crates/iuos-ring0/   Rust Ring-0 安全微内核（租约、一次性令牌、审计链与持久化）
twin_hub/            数字孪生汇聚网关、SQLite 时序回放与离散事件仿真引擎
southbound_kit/      纯 Python 标准库南向协议 v1/v1.1 规范、Schema、样例与接收器
southbound_bridge/   面向开源工业软件的南向参考适配桥
deploy/              Docker Compose 编排、ERPNext 插件 (iuos_mes)、建厂脚本与场景
desktop/             Windows C# WebView2 宿主与原生 TypeScript 驾驶舱界面
dsh/                 DeepSeek Harness 配置补丁与业务 SOP
scripts/             构建、架构守卫、验证门禁、性能基准与操作员终端
tests/               单元、契约、纯标准库穷举参考器与集成测试
```

---

## 快速开始

主验证平台为 **Windows x64**（CPython 3.13、Rust ≥ 1.89.0、Node.js ≥ 24.9.0）。

```powershell
# 1. 安装依赖并预热 Cargo 锁定缓存
py -3.13 -m venv .venv
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $py -m pip install -e . tzdata
npm install --prefix .tmp/dsh-tools '@deepseek-ai/dsh@0.2.2-rc.1'
$env:PATH = "$PWD\.tmp\dsh-tools\node_modules\.bin;$env:PATH"
cargo fetch --locked

# 2. 构建 Ring-0 DLL 并运行默认验证门禁（无需 Docker）
& $py scripts/build_ring0.py
& $py scripts/verify.py
```

### 更多文档

- **系统架构与接口契约**：[ARCHITECTURE.md](ARCHITECTURE.md)
- **两票制审批与运维边界**：[BATCH2_OPERATIONS.md](BATCH2_OPERATIONS.md)
- **开源工业软件部署与建厂**：[deploy/compose.yml](deploy/compose.yml) · [deploy/.env.example](deploy/.env.example) · [deploy/bootstrap/README.md](deploy/bootstrap/README.md) · [deploy/frappe_app/README.md](deploy/frappe_app/README.md)
- **南向协议与参考桥**：[southbound_kit/README.md](southbound_kit/README.md) · [PROTOCOL_V1.md](southbound_kit/PROTOCOL_V1.md) · [PROTOCOL_V1_1.md](southbound_kit/PROTOCOL_V1_1.md) · [southbound_bridge/README.md](southbound_bridge/README.md)
- **AI 智能体配置（DSH）**：[dsh/README.md](dsh/README.md)

---

## 使用边界、安全与许可

- **边界声明**：本仓仅提供源码与配置模板（不含预编译二进制或容器镜像），**不授予生产操作权**。人员签批当前仅支持既有 HMAC 通道；PLC 有界模型检测（BMC）受模型、假设与步数限制，不替代 IEC 61508 / ISO 13849 功能安全评审。
- **安全报告**：请通过 [SECURITY.md](SECURITY.md) 指引的私密渠道报告漏洞，勿在公开 Issue 提交密钥、连接文件、现场拓扑或数据库副本。
- **开源许可**：Copyright 2026 mzyox。项目主体采用 [Apache-2.0](LICENSE)（详见 [NOTICE](NOTICE)）；[deploy/frappe_app/](deploy/frappe_app/) 保留 [MIT](deploy/frappe_app/LICENSE)，与 ERPNext（GPL-3.0）组合再分发时须履行适用的 GPL 义务。第三方依赖与外部镜像说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
