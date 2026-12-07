# 特征数据契约与数值规范 (SPEC)

## 1. 输入事件与标识契约

- **柜号标识 (`cabinet_id`)**：必须始终以字符串存储和传输，禁止转换为整型；例如 `"00419"`、`"00082"` 保留完整前导零。
- **时间戳统一规则**：支持 ISO-8601（含 `Z`、显式时区偏移 `+08:00`）与 Unix 纪元秒数值，内部全部归一化为 UTC 浮点秒；严格以闭开截止关系 `event_ts <= cutoff_ts` 界定可用历史窗口。
- **空值哨兵集合**：`None`、`""`、`"-"`、`"N/A"`、`"NA"`、`"NULL"`、`"NONE"`、`"离线"`、`"未知"`、`NaN`、`Inf` 统一归类为缺失态，与真实物理值 `0.0` 严格区分。

## 2. 跨代特征结构与单位转换公式

| 字段 | v1 原始来源 | v2 原始来源 | v3 目标标准字段 | 换算公式 |
|---|---|---|---|---|
| 温区温度 | `temp_value` + `temp_unit="F"` | `temp_value` + `temp_unit="K"` | `zone_temp_c` (°C) | `(F - 32.0) * 5.0 / 9.0`；`K - 273.15` |
| 门磁开合频次 | `door_events_15m` | `door_open_count_1h` | `door_open_freq_hr` (次/小时) | `door_events_15m * 4.0`；`float(door_open_count_1h)` |
| 相对湿度 | 缺失默认哨兵 | `humidity_value` | `zone_humidity_pct` (%) | 保留原始浮点或进入探头兜底链 |

## 3. Welford 归一化与批对齐精度容限

- **单趟均值方差**：
  $$\delta_n = x_n - \mu_{n-1}, \quad \mu_n = \mu_{n-1} + \frac{\delta_n}{n}, \quad M_{2,n} = M_{2,n-1} + \delta_n (x_n - \mu_n)$$
  $$\sigma = \sqrt{\max(M_{2,N} / N, 0.0) + \varepsilon}, \quad \varepsilon = 10^{-8}$$
  当 $\max(M_{2,N}/N, 0.0) \le 10^{-12}$ 时输出标准化值 `0.0` 并附带 `ZERO_VARIANCE_CHANNEL` 诊断标识。
- **高精度参考容限**：与 50 位 `decimal.Decimal` 参考实现对比，标准差与归一化分值绝对误差 `< 1e-6`。
- **批不变性容限**：动态对齐打包（`restock_batch_pack`）单柜输入与混批输入对应有效货道输出误差 `< 1e-6`。

## 4. 探头三级兜底优先级与原因码表

1. **Tier 1 (`tier1_primary`)**：主探头数据非空、非陈旧（`cutoff_ts - event_ts <= max_probe_staleness_sec`）且通过温区物理范围与 Z-Score OOD 校验，置信度 `1.0`。
2. **Tier 2 (`tier2_zone_peer`)**：主探头故障或断连时，仅汇总同 `zone_key::cabinet_model` **在线同伴**在截点前仍新鲜（`cutoff - max_probe_staleness <= event_ts <= cutoff`）且通过 OOD 校验的有效读数均值，置信度 `0.78`。无时间戳的遗留同伴快照依据其 `fresh` 标志判定。
3. **Tier 3 (`tier3_store_baseline`)**：同片区无有效同型柜时回退至门店静默基线（`configs/cabinet_baselines.json`），置信度 `0.52`。
4. **不可用拒判 (`unavailable`)**：三层均缺失或发生无基线 OOD 异常时返回降级拒判标识 `UNAVAILABLE_OOD_REJECT`，温湿均为 `null`，置信度 `0.0`。

### 4.1 同伴资格与温差闸门（补货防补错）

- **在线与新鲜度资格**：离线同伴（`online=false`）直接剔除；乱序上报中 `event_ts > cutoff_ts` 的未来读数剔除；早于新鲜窗口的陈旧读数剔除。同伴资格判定结果按 `config_hash + 组键 + 截点` 缓存，策略发布或回滚后缓存整体失效，按现行规则重新判定，旧资格不跨版本复用。
- **最少样本数**：合格同伴数低于 `peer_eligibility_gate.min_qualified_peer_count`（默认 2）时，追加 `PEER_SAMPLE_INSUFFICIENT`，估计标记为不可信。
- **离散度闸门**：合格同伴温度极差 `max-min > peer_temp_spread_limit_c`（默认 2.0°C）或湿度极差 > `peer_humidity_spread_limit_pct`（默认 12.0 个百分点）时，分别追加 `PEER_TEMP_SPREAD_HIGH` / `PEER_HUMIDITY_SPREAD_HIGH`，并统一追加 `PEER_ESTIMATE_UNTRUSTWORTHY`，置信度置 `0.0`。数值估计仍保留用于诊断，但不得驱动常规补货排序。

### 4.2 门店补货处置状态（特征帧字段）

| `restock_status` | 触发条件 | `restock_eligible` | 是否进常规排序 |
|---|---|---|---|
| `restock_ready` | Tier-1 健康，或通过闸门的 Tier-2/Tier-3 估计 | `true` | 是，产出 `restock_urgency_score` |
| `peer_review_hold` | Tier-2 同伴估计未通过温差/湿度/样本数闸门 | `false` | 否，紧急度分为 `null`，列入 `peer_review_hold_cabinets` |
| `manual_inspection_pending` | 温湿均无法估计（Tier-0 拒判） | `false` | 否，紧急度分为 `null`，列入 `manual_inspection_pending_cabinets` |

### 原因码清单

| 原因码 | 触发条件 |
|---|---|
| `FUTURE_LEAK_TRUNCATED` | 事件时间晚于 `cutoff_ts` |
| `NULL_SENTINEL_DETECTED` | 探头读数命中空值哨兵 |
| `OOD_PROBE_SPIKE` | 温度或湿度超出温区物理极限或 Z-Score 阈值 |
| `STALE_PROBE_READING` | 主探头心跳超时 |
| `TIER2_PEER_FALLBACK` | 已降级至同片区同型柜均值 |
| `TIER3_STORE_BASELINE` | 已降级至门店静默基线 |
| `PEER_OFFLINE_EXCLUDED` | 同伴柜离线，不具备兜底资格 |
| `PEER_FUTURE_READING_EXCLUDED` | 同伴读数晚于截点（乱序未来数据），剔除 |
| `PEER_STALE_READING_EXCLUDED` | 同伴读数超出新鲜窗口或 `fresh=false`，剔除 |
| `PEER_SAMPLE_INSUFFICIENT` | 合格在线同伴数低于最少样本数 |
| `PEER_TEMP_SPREAD_HIGH` | 合格同伴温度极差超阈，估计可能误导补货 |
| `PEER_HUMIDITY_SPREAD_HIGH` | 合格同伴湿度极差超阈 |
| `PEER_ESTIMATE_UNTRUSTWORTHY` | 同伴估计未通过离散度/覆盖闸门，禁止进入常规排序 |
| `PEER_POOL_UNAVAILABLE` | 同区同型号无任何合格在线同伴 |
| `UNAVAILABLE_OOD_REJECT` | 温湿均无法估计，转人工待查 |
| `ZERO_VARIANCE_CHANNEL` | 货道特征方差低于零方差阈值 |
| `FEATURE_DAG_CYCLE` | 衍生特征依赖存在循环路径 |
| `STALE_VERSION_CONFLICT` | 版本提交携带陈旧 `expected_version` |
| `EMPTY_COHORT` / `NO_POSITIVE_SAMPLES` | 离线评测分桶为空或无正样本 |
