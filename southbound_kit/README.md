# IUOS 南向接口 v1 联调套件

适配团队可在 Python 3.11 及以上版本解压运行。接收器、校验器和浏览器看板只用标准库。协议与报文版本均为 `"1.0"`，本次交付对应 T1 v1.1 冻结要求。

## 接收厂区数据

在含本文件的目录运行以下命令，打开终端打印的本机地址。源码仓库中的模块名为 `southbound_kit.mock_receiver`。

```sh
python -m mock_receiver serve --port 8900 --db .tmp/receiver.sqlite3
```

1. 向 `POST /api/southbound/v1/register` 提交厂区、回调地址、连接模式及完整能力声明。随后向三个 ingest 端点推送事件。[请求样例](examples/push.json)
2. 看板显示模式、各流连续水位与缺口、原始报文和回执。点击开放缺口旁的「断点补拉」从当前选定的适配器恢复。超出保留窗口时，接收器核验全量快照并单独记录未实收的序号区间。
3. 重启时使用同一个 `--db`。默认路径为当前工作目录下的 `.tmp/receiver.sqlite3`。注册、事件原文、载荷摘要、原回执、水位、快照基线和实时设备状态随 SQLite 文件持久保存。浏览器 SSE 调试缓存仅保存在运行进程中。
4. 跨主机联调时用 `--host` 选择测试网卡，`--receiver-url` 设置适配器实际可达的回调根地址。看板与本地见证程序在受控工作站运行。

若需定位厂商报文中的未知字段，在 `serve` 或 `verify` 命令加入 `--strict-unknown-fields`。错误返回首个未声明字段的完整路径。默认接收器保留并忽略扩展字段的业务含义。

## 在隔离厂区运行六关

准备一个明确声明 `environment_mode="validation"` 的适配器。注册与健康接口必须对同一厂区给出相同的七域布尔矩阵。按照实际能力提供专用可逆数据，例如专用空闲订单的合法排程、派工及隔离虚拟控制目标。提供真实来源的 SCADA 遥测和 MES 确认实绩，确保 `/events` 可按源和流原样补拉。生产实例会拒绝验收探测写。

```sh
python -m mock_receiver verify --adapter-url http://127.0.0.1:8910 --db .tmp/receiver.sqlite3 --witness-file ./plant_witness.py --output certificate.json
```

浏览器也可运行同一套验收。为 `serve` 添加同样的 `--witness-file` 参数，再选择适配器并点击「一键运行 6 关读写验收」。CLI 的 `--port` 可固定回调端口，`--push-timeout` 控制等待主动推送的秒数。通过时退出码为 0，未通过为 1。输出文件包含每一关的证据或失败原因。

### 本地见证程序

`--witness-file` 是操作员选择的可信本机 Python 源文件，解压包中不附带现场凭据或厂区专用程序。接收器按运行账户权限加载此文件。部署时核对代码、授权范围和目标地址，使用隔离验证资源。网络请求和注册报文没有加载见证代码的入口。

程序须导出上下文管理器 `witness(kind, context)`。它使用独立的工业软件接口或受控验证设施，在指定时刻制造并观察外部变化，保留现场证据，并在退出时还原自己的改动。上下文提供适配器地址、厂区以及相关快照或写入请求。见证者在上下文结束时记录实际观察结果 `observed`。人工冲突验证还需提供 `approve(preview)`，逐项核对差异后确认。实现应覆盖读取期间版本变化、写后独立回读不一致、适配器持久化重启和外部人工修改。见证缺失或结论不符时报告保留失败或未测状态。厂区侧自行控制见证入口和证据来源。

## 阅读证书

看板列出七域 × 四能力矩阵，每格为 `PASS`、`FAIL`、`NOT_SUPPORTED` 或 `NOT_TESTED`。证书分列接收器自检、适配器符合性、现场业务数据、写入及恢复证据。任一已声明能力未测或失败时，`conformance_passed` 为 `false`。六关通过代表已声明能力满足南向协议 v1 符合性要求。正式投产仍须完成联合集成、现场数据质量、性能与生产授权验收。

`certificate_sha256` 用于内容完整性核验，`sha256` 为旧客户端保留字段。先取出两个摘要字段，对其余内容进行 UTF-8 规范 JSON 编码并校验 `certificate_sha256`。

```python
import hashlib
import json
from pathlib import Path

report = json.loads(Path("certificate.json").read_text(encoding="utf-8"))
report.pop("sha256", None)
expected = report.pop("certificate_sha256")
body = json.dumps(report, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
assert hashlib.sha256(body.encode("utf-8")).hexdigest() == expected
```

协议列出了每项业务账本和错误的处理方式。[协议](PROTOCOL_V1.md) · [Schema](schemas/protocol_v1.json) · [混流快照](examples/automotive.json) · [合装快照](examples/assembly.json)
