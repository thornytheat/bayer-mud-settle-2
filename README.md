> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 拜耳法高压溶出赤泥絮凝沉降微批分片聚合与批不变引擎 (`bayer_mud_settle`)

针对氧化铝拜耳法高压溶出与赤泥絮凝沉降工段的矿浆实时流，本工程提供微批切分、版本化特征校准、沉降槽物理围栏、高精度确定性分片归约、版本锁定参数步进与 SQLite WAL 检查点管理能力，确保单条、不均等微批、合批、乱序与多分片归约五种执行形态下溢流澄清沉降速率模型参数与统计快照严格等价。

## 本机纯 Python 快速验证与 CLI 探测

项目仅依赖 Python 3.11 标准库，无需安装第三方包，可直接在源码目录运行单元测试与 CLI 工具：

```bash
# 运行全部单元测试（unittest）
PYTHONPATH=src python3 -m unittest discover -s tests -v

# 或使用 pytest 运行测试套件
PYTHONPATH=src pytest -q

# 运行端到端沉降对齐演示与五态等价校验
PYTHONPATH=src python3 -m bayer_mud_settle demo

# 运行吞吐量、P95 延迟与 tracemalloc 内存基准
PYTHONPATH=src python3 -m bayer_mud_settle bench --slurries 600 --window-size 60

# 运行故障回放、幂等去重、迟到撤回与大偏移方差校验
PYTHONPATH=src python3 -m bayer_mud_settle fault-replay

# 运行管控底线对抗核对（故障极值不抬尾 / 全缺失不参算 / 严重单指标与扭矩断线 /
# 乱序分批与换版回滚对账 / 600 矿浆耗时内存预算），输出 G1-G6 九项结果
PYTHONPATH=src python3 -m bayer_mud_settle guard-check

# 一键核对：九项底线 + 全量单测，并写出 reports/guardrail_verification.json
python3 scripts/guardrail_check.py

# 启动本机 HTTP JSON 服务（默认监听 8080）
PYTHONPATH=src python3 -m bayer_mud_settle serve --host 127.0.0.1 --port 8080 --db ./bayer_mud.sqlite
```

## 系统模块与分层依赖

代码位于 `src/bayer_mud_settle/`，由 7 个独立领域子包按无环有向图（DAG）组织，跨模块仅通过公开契约与服务接口衔接：

- `slurry_window`：矿浆批次接入、半开时间窗 `[start, end)` 边界裁切、迟到水线过滤、停机/填充空槽掩码与规范键微批切分。
- `floc_calibrate`：版本化絮凝剂加药量/固含比/苛性比/温度/硅铝比缩放、缺失哨兵隔离、极端尺度 (`1e120` / `1e-120`) 稳健压缩与零方差列防除零。
- `thickener_fence`：沉降槽翻槽/耙架过载与进料堵管异常降权拦截、物理上下界裁决；内置全缺失帧完整性闸门、硅铝比仪表故障极值防护、严重单指标硬隔离（扭矩≥95%/密度≥1.72）、扭矩断线检出，以及“可信高硅长尾 ≥0.85 保留 / 仪表故障但有权威标签的稀缺样本 0.5 疑似档”的分级裁定，既防故障极值穿透抬尾，又不一刀切损失稀缺样本。
- `autoclave_agg`：多沉降槽分片确定性归约，基于规范键排序与 48 位精度 `Decimal` 锚定差值矩合成器，在 `1e9 + delta` 大偏移场景下保持五态等价。
- `clarify_step`：版本锁定的线性-二次混合沉降速率模型，按有效权重累计微批梯度、换版显式清零隔离并执行 L2 范数限幅更新。
- `bauxite_ckpt`：SQLite WAL 检查点存储，管理规则版本表、槽位快照、幂等批次去重、乐观锁版本校验及迟到/错误批次原子撤回重放。
- `overflow_probe`：批前/批后沉降速率 RMSE 对账、五态等价自动对拍校验与线性吞吐/P95/内存基准测量。

## HTTP JSON 接口与配置

默认配置位于 `config/thickener_cfg.json`（时间窗参数、步进超参、版本化校准规则）与 `config/ore_bounds.json`（物理边界、翻槽与堵管判定阈值、严重单指标/扭矩断线/全缺失闸门、硅铝比可信带、高硅铝比长尾保留与疑似折扣、600 矿浆性能预算）。所有管控底线阈值均为配置化裁定，`guard-check` 报告的 `config_bottom_lines` 会固化当次生效值。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` | 服务存活状态、当前激活规则版本与 SQLite 日志模式 |
| `GET` | `/routes` | 返回全部已注册 HTTP 路由清单 |
| `POST` | `/bayer/settle/align` | 对输入矿浆批次执行窗口切分、校准、围栏、归约与参数步进提交 |
| `GET` | `/bayer/settle/state` | 查询指定 `slot_id` 的模型参数快照、批次账本与审计记录 |
| `POST` | `/bayer/settle/retract` | 撤回指定已提交批次并重放后续批次以恢复一致状态 |
| `POST` | `/bayer/settle/rules` | 注册或切换版本化特征校准规则配置 |

详细架构设计与数据契约见 `docs/DESIGN.md` 与 `docs/SPEC.md`。

## 可选容器化部署

如需以单容器方式运行服务（宿主机端口 `18544` 映射到容器 `8080`，SQLite 数据卷持久化至 `/data/bayer_mud.sqlite`），可执行：

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18544/healthz
docker compose down
```
