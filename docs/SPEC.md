# 接口与契约规范 (`bayer_mud_settle`)

## 1. 输入矿浆遥测契约 (`SlurryTelemetryRecord`)

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `event_ts_ms` | `int` | 是 | 采样事件 UTC 毫秒时间戳 |
| `autoclave_id` | `str` | 是 | 高压溶出釜编号（如 `AC-HP1`） |
| `thickener_id` | `str` | 是 | 沉降槽编号（如 `TH-01`） |
| `sample_seq` | `int` | 是 | 槽位采样单调序号 |
| `floc_dosage_gpt` | `float` | 是 | 絮凝剂单耗（g/t 干赤泥） |
| `solids_pct` | `float` | 是 | 进料矿浆固含百分比（%） |
| `caustic_ratio` | `float` | 是 | 苛性比（Na2O / Al2O3 摩尔比） |
| `temp_c` | `float` | 是 | 沉降槽料浆温度（°C） |
| `si_al_ratio` | `float` | 是 | 原矿硅铝比 |
| `settling_velocity_m_h` | `float` | 是 | 实测赤泥沉降速率（m/h） |
| `feed_flow_m3h` | `float` | 否 | 进料流量（m3/h，默认 `120.0`） |
| `rake_torque_pct` | `float` | 否 | 耙架扭矩占比（%，默认 `42.0`） |
| `feed_pipe_kpa` | `float` | 否 | 进料管压（kPa，默认 `210.0`） |
| `underflow_density_kg_l` | `float` | 否 | 底流密度（kg/L，默认 `1.38`） |
| `ore_grade` | `str` | 否 | 矿石类型标签（如 `STANDARD_BAUXITE`、`HIGH_SI_AL`） |
| `slot_kind` | `str` | 否 | 槽位类型（`ACTIVE` / `PADDING` / `SHUTDOWN` / `IDLE` / `FLUSH`） |
| `slot_weight` | `float` | 否 | 样本基础权重（默认 `1.0`） |
| `is_idle_slot` | `bool` | 否 | 停机空槽标记（默认 `false`） |
| `bed_turnover_flag` | `bool` | 否 | 沉降槽翻槽告警标记（默认 `false`） |
| `rule_version` | `str` | 否 | 特征校准规则版本（默认 `floc-v1`） |

## 2. 窗口、掩码与围栏判定规则

1. **半开时间窗**：仅保留满足 `window_start_ms <= event_ts_ms < window_end_ms` 的记录；等于 `window_start_ms` 归入当前窗，等于 `window_end_ms` 归入下一相邻窗，杜绝跨窗重复计入。
2. **迟到水线**：当配置 `watermark_ms` 时，若 `event_ts_ms < watermark_ms - allowed_lateness_ms`，标记为 `LATE_WATERMARK_EXPIRED` 且有效权重置 `0`。
3. **空槽与重复键掩码**：`is_idle_slot=true`、`slot_kind` 属于非活动类别、`feed_flow_m3h <= 0` 或 `slot_weight <= 0` 的槽位均置 `valid_mask=false`；同一规范键 `(event_ts_ms, autoclave_id, thickener_id, sample_seq)` 仅保留首条有效记录。
4. **特征校准与防异常**：
   - 命中哨兵值（`-999`、`-9999`、`999999`）或 `NaN/Inf` 时置缺失标记并映射至中心零点。
   - `spread <= 1e-30` 的零方差特征直接输出 `0`，避免除零。
   - 绝对值 `>= 1e12` 的极端输入（如 `1e120`）经 48 位精度对数有界压缩至 `[-scale_cap, +scale_cap]`，微小量级（如 `1e-120`）保持十进制精度无下溢异常。
5. **物理围栏与长尾保留（分级裁定，底线阈值由 `config/ore_bounds.json` 配置）**：
   - 沉降速率越过硬边界 `[0.05, 12.0]` 或发生进料堵管（`feed_pipe_kpa >= 480` 且 `feed_flow_m3h <= 6.0`）时，直接隔离（权重乘子 `0`）。
   - **完整性闸门**：6 个核心通道（5 项校准特征 + 沉降速率）全部为哨兵/NaN/Inf 时判 `FULLY_MISSING_TELEMETRY`；5 项成分特征全部缺失而目标仍在时判 `ALL_FEATURE_CHANNELS_MISSING`；二者均直接隔离（乘子 `0`），全缺失矿浆不进入归约、步进与对账。
   - 翻槽标志、耙架扭矩 `>= 84%`、底流密度 `>= 1.62` 命中两项及以上直接隔离，单项触发降至保底故障权重 `0.05`。
   - **严重单指标底线**：耙架扭矩 `>= 95%`（`rake_torque_pct.critical_limit`）或底流密度 `>= 1.72 kg/L`（`underflow_density_kg_l.critical_spike`）时，即使仅命中一项也直接隔离（`RAKE_TORQUE_CRITICAL_OVERLOAD` / `UNDERFLOW_DENSITY_CRITICAL_SPIKE`）。
   - **扭矩断线检测**：`rake_torque_pct` 命中哨兵（`-999/-9999/999999`）、NaN/Inf 或低于 `signal_valid_min=0`（负值）时判 `RAKE_TORQUE_SIGNAL_LOST/INVALID`，不再静默放行：单独出现降至保底权重 `0.05`；与任一翻槽证据叠加时按多异常直接隔离。
   - **硅铝比仪表极值防护**：`si_al_ratio` 为哨兵/非有限、`abs >= 1e12` 或超出物理可信带 `[0, 1]` 时标记 `SI_AL_ANALYZER_FAULT`，该读数**不得**作为高硅长尾证据，不得触发 `LONG_TAIL_PRESERVED` 的 `0.85` 保底；故障帧权重不得高于同帧替换为正常硅铝比读数的反事实裁决。
   - 高硅铝比难沉降矿石（**有效** `si_al_ratio >= 0.135` 且位于可信带，或矿石标签属于 `HIGH_SI_AL` / `DIASPORE_HARD` / `REFRACTORY_TAIL`）在无机械应力（无扭矩预警 `>68%`、无密度越界）且沉降速率位于 `[0.18, 1.45]` 时，标记 `LONG_TAIL_PRESERVED` 并保护有效权重不低于 `0.85`；存在机械应力时保留软罚权、不抬回保底。
   - **稀缺样本折中档**：硅铝比仪表故障但存在权威矿石标签佐证、且沉降速率位于慢沉降带时，改判 `LONG_TAIL_SUSPECTED`，按 `long_tail_high_si_al.suspected_tail_weight=0.5` 折扣保留（更强的其他罚权仍可继续压低），既杜绝故障极值穿透抬尾，又不一刀切损失稀缺难沉降样本。
6. **管控底线核对命令**：`python3 -m bayer_mud_settle guard-check [--report PATH]` 执行 G1–G6 九项对抗核对（故障极值不抬尾、可信长尾/疑似档、全缺失排除、严重单指标与断线、五态等价、乱序分批归约、乱序幂等回放、换版回滚等价、600 矿浆耗时/内存预算），全部通过时进程退出码 `0`，否则 `1`；`scripts/guardrail_check.py` 进一步串联全量 unittest 并写出 `reports/guardrail_verification.json`。

## 3. 数值精度与五态等价验收指标

- 内部归约与步进计算精度：`Decimal` 48 位有效数字。
- 五态对拍容差：单条、不均等微批、合批、乱序与多沉降槽分片归约五种模式之间，统计矩最大绝对偏差 `<= 1e-12`，模型权重与偏置最大绝对偏差 `<= 1e-12`，且规范键摘要完全一致。
- 大偏移稳健性：在 `1e9 + delta` 偏移序列上，归约方差与去偏移真实方差绝对误差 `<= 1e-20`。

## 4. HTTP API 契约

### `POST /bayer/settle/align`
请求体字段：`batch_id`（必填）、`records`（必填数组），可选 `slot_id`、`window_start_ms`、`window_end_ms`、`watermark_ms`、`micro_batch_size`、`size_schedule`、`rule_version`、`expected_revision`、`allow_version_upgrade`。
状态码：`200` 成功（含幂等重放回执）；`400` 参数错误；`409` 乐观锁冲突、摘要冲突或规则版本不匹配。

### `GET /bayer/settle/state?slot_id=thickener-main`
返回当前槽位检查点快照（`revision`、`rule_version`、`weights`、`bias`）、已注册规则版本、SQLite 日志模式、批次账本与最近审计事件。

### `POST /bayer/settle/retract`
请求体字段：`batch_id`（必填），可选 `slot_id`、`expected_revision`。
状态码：`200` 成功返回撤回与重放批次列表；`404` 批次不存在或已撤回；`409` 乐观锁冲突。

### `POST /bayer/settle/rules`
请求体字段：`rule_version`（必填）、`profile`（必填对象，含 `scale_cap`、`sentinel_values` 与 5 项特征 `center`/`spread`）、可选 `activate`（布尔值）。

## 5. CLI 命令契约

- `python3 -m bayer_mud_settle demo [--db PATH]`：执行演示批次与五态等价验证，输出 JSON。
- `python3 -m bayer_mud_settle bench [--slurries N] [--window-size W]`：输出含 `throughput_slurries_per_sec`、`p50_ms`、`p95_ms`、`peak_kb` 的 JSON 基准报告。
- `python3 -m bayer_mud_settle fault-replay [--db PATH]`：执行极值/哨兵/长尾/翻槽注入、幂等重放、批次撤回及大偏移方差校验，输出 JSON。
- `python3 -m bayer_mud_settle guard-check [--db PATH] [--report PATH]`：执行管控底线 G1–G6 九项对抗核对并输出 JSON（`overall_passed` 为总闸门，失败退出码 `1`）；`scripts/guardrail_check.py` 额外运行全量单测并落盘 `reports/guardrail_verification.json`。
- `python3 -m bayer_mud_settle serve [--host HOST] [--port PORT] [--db PATH]`：启动多线程 HTTP 服务。

## 6. 契约扩展预留（二期规划）

- `ShardReductionSnapshot` 采用版本化字典序列化格式，二期可向后兼容新增 `overflow_ss_cov` 与 `underflow_solids_moments` 字段而不破坏既有 SQLite 账本读取。
- `POST /bayer/settle/rules` 预留了规则版本元数据扩展位，后续可承载矿区配矿批次关联与自动漂移触发阈值。
