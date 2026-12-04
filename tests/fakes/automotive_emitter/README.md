# 确定性汽车制造发数器

在仓库根目录运行。仅监听本机回环端口，使用 `simulation.automotive.*` 命名空间和独立临时 SQLite 文件。不会连接 ERPNext、frePPLe、FUXA 或 PLC。

```powershell
python -m tests.fakes.automotive_emitter --seed 17 --scenario network_drop_and_retransmit
python -m tests.fakes.automotive_emitter --seed 17 --scenario marriage_shortage --units 1000 --seconds 120 --output .tmp/trace.json
python -m unittest tests.contract.test_t1_freeze -v
```

第一条命令输出适配器 URL，提供协议的健康、快照、版本、受控写入、回滚、推送及事件补拉接口。第二条命令导出冻结快照、完整有序发数历史以及实际网络发送序列。同样的参数会产生同样的 JSON。仿真时钟仅随 `advance(seconds)` 的正整数参数推进，壁钟时间和进程调度不会改变报文。运行仿真不会写入现场。

| 工况 | 可观察的变化 |
| --- | --- |
| `normal_shift` | 焊装、涂装、总装过站，WBS/PBS 进出与停留，带父子件绑定 |
| `rush_order` | 新增高权重订单和短交期 |
| `machine_outage` | 涂装设备故障，禁止在故障设备开工 |
| `material_delay` | 指定选装件到货延迟到班次第 3600 秒，需料单件等待 |
| `buffer_full` | PBS 期初满载，下游未放行时限制上游完工 |
| `marriage_shortage` | 电池子件转为 hold，绑定解除，父件在合装前等待 |
| `network_drop_and_retransmit` | 乱序推送、漏发和重复投递，原始缺包保留在 `/events` |

契约测试为每种工况运行真实本地 HTTP 和六关验收，故障见证只在测试进程或显式选择的本机驱动中启用。仿真证据使用 `data_origin=synthetic`。独立包不会包含本目录。
