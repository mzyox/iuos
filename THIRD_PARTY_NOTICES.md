# 第三方软件与许可范围

本次交付为 IUOS 源码。仓库主体采用 [Apache-2.0](LICENSE)，`deploy/frappe_app/` 全目录保留 [MIT](deploy/frappe_app/LICENSE)，版权归 mzyox。项目声明见 [NOTICE](NOTICE)。下列外部软件由安装者另行获取，表中“随仓”指本源码仓是否包含对应软件本体。引用名称、安装命令、配置和锁文件均不改变上游许可。

## 工业软件与基础服务

| 软件及上游依据 | 配置版本或范围 | 许可与核验边界 | 随仓 |
|---|---|---|---|
| [ERPNext](https://github.com/frappe/erpnext/blob/v16.61.0/license.txt) | v16.61.0 | GPL-3.0，已核该标签的 GPLv3 原文，未推定额外版本授权 | 否 |
| [Frappe Framework](https://github.com/frappe/frappe/blob/version-16/LICENSE) | [ERPNext 声明](https://github.com/frappe/erpnext/blob/v16.61.0/pyproject.toml)要求 `>=16.60.0,<17.0.0` | MIT，镜像内实际版本待核 | 否 |
| [frePPLe Community](https://github.com/frePPLe/frepple/blob/9.19.0/COPYING) | 9.19.0 | 源码可按 MIT 使用，frePPLe bv 另提供商业授权 | 否 |
| [FUXA](https://github.com/frangoteam/FUXA/blob/v1.3.6/LICENSE) | 1.3.6，`IUOS_FUXA_TAG` 可覆盖 | MIT，适用于该源码标签。字体、Modbus 插件和 Node 依赖另按各自许可处理，具体版本待核 | 否 |
| [OpenPLC Runtime](https://github.com/Autonomy-Logic/openplc-runtime/blob/v4.4.0/webserver/restapi.py) | v4.4.0 | 已查参考源码标为 `GPL-3.0-only`；`v4.4.0` 镜像 digest 与源码提交的对应关系待核 | 否 |
| [MariaDB Server](https://github.com/MariaDB/server/blob/11.8/COPYING) | 11.8 | GPLv2 系列，具体补丁版和附加组件待核 | 否 |
| [Redis](https://github.com/redis/redis/blob/6.2/COPYING) | 6.2-alpine | BSD-3-Clause，按 6.2 版本线登记，具体补丁版待核 | 否 |
| [PostgreSQL](https://github.com/postgres/postgres/blob/REL_16_STABLE/COPYRIGHT) | 16 | PostgreSQL License，具体补丁版待核 | 否 |

**组合再分发。** IUOS MES 插件通过 Frappe 钩子在 ERPNext 进程内运行并直接导入其库存函数。单独分发插件时应保留 MIT 版权和许可全文。与 ERPNext（GPL-3.0）组合再分发时，对适用 GPLv3 的组合须遵守 GPLv3，包括保留版权与许可声明、标明修改、随附许可并按适用方式提供完整对应源码。只读挂载不免除这些义务。初始化脚本也会在 frePPLe 容器内执行资源层级管理代码。

[部署模板](deploy/compose.yml)包含 IUOS 的服务配置，ERPNext 的通用反向代理参数可参照 [Frappe Docker 部署示例](https://github.com/frappe/frappe_docker/blob/main/pwd.yml)。如转发镜像、离线介质或设备，应逐一核对上游程序、客户端、插件、字体、基础系统及其声明。Docker Desktop [使用条款](https://www.docker.com/legal/docker-subscription-service-agreement/)另行适用。

### 镜像清单快照

2026-12-05（北京时间），匿名读取官方注册表返回的清单，对原始响应计算 SHA-256，并与注册表的摘要响应头比对。下表均为十六进制 SHA-256。标签可能移动，表中摘要仅记录核验时点。未下载镜像层，未进行启动测试或验证构建来源证明。

| Compose 引用 | 多架构索引 | linux/amd64 子清单 |
|---|---|---|
| `ghcr.io/frepple/frepple-community:9.19.0` | `85140cb40f3df23ba1d5afbf7cdfd9dab0c946b7391db941a95b6c06648baf53` | `0b63bd21f5246aa1eb909794ee57eaefadbc6ff19f698d63e35601196bc31f07` |
| `ghcr.io/autonomy-logic/openplc-runtime:v4.4.0` | `b9f9ba95151c40a1eaa761145b71868379df75454453b1b238ce52893844a7ba` | `eb644a24530f4b2bd77576fff7fb9fabd72ecf1140fde142e6dda143e70f69a7` |
| `frangoteam/fuxa:1.3.6` | `c7dcc01167ff43a141334a97ec46191653d9b1b74472703280ae7e05514e33ff` | `8048daf37139194c9ec1ff3e2b296e10d8e0ed8d9e0451fe7a61467ee4c40446` |
| `frappe/erpnext:v16.61.0` | `5d7c63b8706465087245f4497f56095672983d0f5d0d0b33737c07d3005d4969` | `e7f76768e57aa7a3b270f1a3689bacc384b1de64c665776cacc4c98308926ce1` |
| `redis:6.2-alpine` | `3f9c6e23ed6bea3b41d0ef709fc164c1a0b7c00d5a21a60e0e9c33ada5496881` | `b2a56a05598dcfe4703818149ede7248ad2f6d1b1112b6ddd462f065b4189dab` |
| `mariadb:11.8` | `f9c8e1499321d4fef75cd16828bfa6e64a108710ab50c27a27e27812f22afc24` | `18a884978dccdcf201eafc7a38d0ca86fec6d37000abf68da951337e1abb4529` |
| `postgres:16` | `ce81150802644ddfac1db4da9e63be6f2a3818aa6ee98a7a28838aeea65dc37a` | `e8a7960781a4aeb21928aa4565124f0e469bd27e0bcc4321d8b9102145312f84` |
| `ghcr.io/autonomy-logic/openplc-runtime (OT)` | `378deec33b371eb09f8344e714d88b48efc7387f631f793371ba9f6a6e381c9f` | `7df7f9e956b1903bc7449aa5afd0a2d82914e92e5caa250755c0d6c77f39f821` |
| `frangoteam/fuxa (OT)` | `e470070d4b9542a6453cf836d960d7f5e502c981b4da53152199405aa26178f1` | `93ffe7a65d6156530036a8b4cbaa7b3bfc6e7a02ccce565add7ea3a49e47b9be` |

最后两行来自 [OT 验证覆盖](deploy/compose.validation-ot.yml)，其固定索引均与默认标签本次解析结果不同。不得据默认标签推定这两张镜像的源码版本。

**frePPLe 名称差异。** [9.19.0 发布说明](https://github.com/frePPLe/frepple/releases/tag/9.19.0)列出 `ghcr.io/frepple/frepple:9.19.0`。同版 [CMake 构建定义](https://github.com/frePPLe/frepple/blob/9.19.0/contrib/docker/CMakeLists.txt)按分支生成镜像名，[发布工作流](https://github.com/frePPLe/frepple/blob/9.19.0/.github/workflows/ubuntu24.yml)推送带版本和版本类型的镜像。Compose 使用的社区版 `frepple-community` 可匿名读取，其 linux/arm64 子清单为 `sha256:eace6b2bff40385a4c455ebe5ff157b212825227576703f1e1ddc40d2e912d73`。不带后缀的 `frepple` 在匿名授权阶段返回 HTTP 403，摘要及是否为同一镜像待核。源码标签对应提交 `ab8430ca26f41bac1f54a8a30070642e91d9b3e9`，根 COPYING 的 Git 对象为 `6726c3941040a457eea40aab0bf4c6a6f92b6c8e`。

## Python 构建与运行依赖

下表按 Windows x64、CPython 3.13 环境获取的 PyPI wheel 元数据和随包声明登记。版本为本次样本，项目直接运行依赖为 OR-Tools 和 Z3，实际解析结果可能变化。

| PyPI 项目 | 版本 | 包声明的许可证 | 随仓 |
|---|---|---|---|
| [absl-py](https://pypi.org/project/absl-py/2.5.1/) | 2.5.1 | Apache-2.0 | 否 |
| [build](https://pypi.org/project/build/1.6.1/) | 1.6.1 | MIT | 否 |
| [colorama](https://pypi.org/project/colorama/0.4.6/) | 0.4.6 | BSD-3-Clause | 否 |
| [immutabledict](https://pypi.org/project/immutabledict/4.3.1/) | 4.3.1 | MIT | 否 |
| [numpy](https://pypi.org/project/numpy/2.5.5/) | 2.5.5 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | 否 |
| [ortools](https://pypi.org/project/ortools/9.15.6755/) | 9.15.6755 | Apache-2.0 | 否 |
| [packaging](https://pypi.org/project/packaging/26.4/) | 26.4 | Apache-2.0 OR BSD-2-Clause | 否 |
| [pandas](https://pypi.org/project/pandas/3.1.2/) | 3.1.2 | BSD-3-Clause | 否 |
| [protobuf](https://pypi.org/project/protobuf/6.33.6/) | 6.33.6 | BSD-3-Clause | 否 |
| [pyproject-hooks](https://pypi.org/project/pyproject-hooks/1.3.3/) | 1.3.3 | MIT | 否 |
| [python-dateutil](https://pypi.org/project/python-dateutil/4.0.0/) | 4.0.0 | BSD-3-Clause | 否 |
| [setuptools](https://pypi.org/project/setuptools/84.2.1/) | 84.2.1 | MIT | 否 |
| [typing-extensions](https://pypi.org/project/typing-extensions/4.16.0/) | 4.16.0 | PSF-2.0 | 否 |
| [tzdata](https://pypi.org/project/tzdata/2026.6/) | 2026.6 | Apache-2.0 | 否 |
| [wheel](https://pypi.org/project/wheel/0.48.0/) | 0.48.0 | MIT | 否 |
| [z3-solver](https://pypi.org/project/z3-solver/5.4.1.0/) | 5.4.1.0 | MIT | 否 |

上表只列包级许可。OR-Tools 的 Windows wheel 含 HiGHS、SCIP 和 protobuf 等本机库，NumPy、pandas 随包提供多份组件声明。再分发 wheelhouse 或捆绑程序时须核对具体制品及其内嵌库，保留适用的许可全文、版权与通知。

## Agent、桌面与 PLC 工具

| 来源 | 版本 | 许可与使用范围 | 随仓 |
|---|---|---|---|
| [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) 的 `@deepseek-ai/dsh`、`@deepseek-ai/dsh-mcp-client`、`@deepseek-ai/dsh-skill-filesystem` | 均为 0.2.2-rc.1 | npm 包声明为 MIT。仓内提供 IUOS 配置补丁、本地插件与 SOP，传递依赖另有各自许可 | 否 |
| [Microsoft.Web.WebView2 SDK](https://www.nuget.org/packages/Microsoft.Web.WebView2/) 和 [WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/) | 本地三个 DLL 文件版本均为 1.0.2903.40，NuGet 包与 Runtime 版本待核 | Microsoft 另行授权。桌面构建会嵌入 Core、WinForms 和 WebView2Loader 三个 DLL，分发 EXE 前须按确切版本核对再分发条件与声明 | 否 |
| [STruC++](https://github.com/Autonomy-Logic/STruCpp/blob/v0.7.0/package.json) | v0.7.0 | GPL-3.0-or-later，适用的运行时文件另有 [COPYING.RUNTIME](https://github.com/Autonomy-Logic/STruCpp/blob/v0.7.0/COPYING.RUNTIME) 例外 | 否 |

STruC++ 运行时例外第 1 版（2025，Autonomy / OpenPLC Project）在满足其编译过程和独立模块等条件时对目标码提供额外许可。生成流程会复制运行时头文件，再将其装入 PLC ZIP。转发头文件源码应保留适用版权、许可与例外原文。此仓不提供生成的 PLC 包。

## Rust 锁定依赖

[Cargo.lock](Cargo.lock) 中的 42 个注册表条目均来自 [crates.io](https://crates.io/)，均不随本源码仓分发。`OR` 表示可选择许可，`AND` 表示须同时满足各项条件。交付 DLL 或 vendored 源码时须按实际纳入的版本、目标和特性附上适用的原文、版权与通知。

已逐包比对锁文件 SHA-256 与归档内许可文件。r-efi 的 AUTHORS 含 MIT 全文与 Apache、LGPL 授权说明。version_check 的旧写法 MIT/Apache-2.0 按二选一列出。

| crates.io 归档 | 版本 | 许可表达式 | 归档内核对的文件 | 随仓分发 |
|---|---|---|---|---|
| [autocfg](https://crates.io/crates/autocfg/1.5.1) | 1.5.1 | `Apache-2.0 OR MIT` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [block-buffer](https://crates.io/crates/block-buffer/0.10.4) | 0.10.4 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [bumpalo](https://crates.io/crates/bumpalo/3.20.3) | 3.20.3 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [cfg-if](https://crates.io/crates/cfg-if/1.0.5) | 1.0.5 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [chrono](https://crates.io/crates/chrono/0.4.45) | 0.4.45 | `MIT OR Apache-2.0` | `LICENSE.txt` | 否 |
| [cpufeatures](https://crates.io/crates/cpufeatures/0.2.17) | 0.2.17 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [crypto-common](https://crates.io/crates/crypto-common/0.1.7) | 0.1.7 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [digest](https://crates.io/crates/digest/0.10.7) | 0.10.7 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [futures-core](https://crates.io/crates/futures-core/0.3.34) | 0.3.34 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [futures-task](https://crates.io/crates/futures-task/0.3.34) | 0.3.34 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [futures-util](https://crates.io/crates/futures-util/0.3.34) | 0.3.34 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [generic-array](https://crates.io/crates/generic-array/0.14.7) | 0.14.7 | `MIT` | `LICENSE` | 否 |
| [getrandom](https://crates.io/crates/getrandom/0.4.3) | 0.4.3 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [itoa](https://crates.io/crates/itoa/1.0.19) | 1.0.19 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [js-sys](https://crates.io/crates/js-sys/0.3.107) | 0.3.107 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [libc](https://crates.io/crates/libc/0.2.191) | 0.2.191 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [memchr](https://crates.io/crates/memchr/2.8.3) | 2.8.3 | `Unlicense OR MIT` | `COPYING`, `LICENSE-MIT`, `UNLICENSE` | 否 |
| [num-traits](https://crates.io/crates/num-traits/0.2.19) | 0.2.19 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [pin-project-lite](https://crates.io/crates/pin-project-lite/0.2.17) | 0.2.17 | `Apache-2.0 OR MIT` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [proc-macro2](https://crates.io/crates/proc-macro2/1.0.107) | 1.0.107 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [quote](https://crates.io/crates/quote/1.0.47) | 1.0.47 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [r-efi](https://crates.io/crates/r-efi/6.0.0) | 6.0.0 | `MIT OR Apache-2.0 OR LGPL-2.1-or-later` | `AUTHORS` | 否 |
| [rustversion](https://crates.io/crates/rustversion/1.0.23) | 1.0.23 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [serde](https://crates.io/crates/serde/1.0.229) | 1.0.229 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [serde_core](https://crates.io/crates/serde_core/1.0.229) | 1.0.229 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [serde_derive](https://crates.io/crates/serde_derive/1.0.229) | 1.0.229 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [serde_json](https://crates.io/crates/serde_json/1.0.154) | 1.0.154 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [sha2](https://crates.io/crates/sha2/0.10.9) | 0.10.9 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [slab](https://crates.io/crates/slab/0.4.12) | 0.4.12 | `MIT` | `LICENSE` | 否 |
| [syn](https://crates.io/crates/syn/2.0.119) | 2.0.119 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [syn](https://crates.io/crates/syn/3.0.10) | 3.0.10 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [thiserror](https://crates.io/crates/thiserror/1.0.69) | 1.0.69 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [thiserror-impl](https://crates.io/crates/thiserror-impl/1.0.69) | 1.0.69 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [typenum](https://crates.io/crates/typenum/1.20.1) | 1.20.1 | `MIT OR Apache-2.0` | `LICENSE`, `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [unicode-ident](https://crates.io/crates/unicode-ident/1.0.27) | 1.0.27 | `(MIT OR Apache-2.0) AND Unicode-3.0` | `LICENSE-APACHE`, `LICENSE-MIT`, `LICENSE-UNICODE` | 否 |
| [uuid](https://crates.io/crates/uuid/1.29.2) | 1.29.2 | `Apache-2.0 OR MIT` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [version_check](https://crates.io/crates/version_check/0.9.5) | 0.9.5 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [wasm-bindgen](https://crates.io/crates/wasm-bindgen/0.2.130) | 0.2.130 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [wasm-bindgen-macro](https://crates.io/crates/wasm-bindgen-macro/0.2.130) | 0.2.130 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [wasm-bindgen-macro-support](https://crates.io/crates/wasm-bindgen-macro-support/0.2.130) | 0.2.130 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [wasm-bindgen-shared](https://crates.io/crates/wasm-bindgen-shared/0.2.130) | 0.2.130 | `MIT OR Apache-2.0` | `LICENSE-APACHE`, `LICENSE-MIT` | 否 |
| [zmij](https://crates.io/crates/zmij/1.0.23) | 1.0.23 | `MIT` | `LICENSE-MIT` | 否 |
