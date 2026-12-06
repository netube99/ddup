# 策略设计与示例模式

[文档导航](index.md) · [策略接口](strategy_guide.md) · [ML 指南](ml_guide.md)

先选满足需求的最小机制再查接口。L0–L4 是示例复杂度地图，非强制开发阶梯；`multi_model` 指多套因子评分状态机，与 ML `models` 正交。

<a id="spec"></a>
## 五要素规格

写策略前必须明确五要素：

| 要素 | 需明确内容 | 对应机制 |
| --- | --- | --- |
| 信号周期 | 哪些决策日买/卖；非调仓日动作 | `select` 时间门控或排名阈值；`on_tick` 维护状态 |
| 入场 | 过滤条件、排序方向、价格触发 | `filter_rules` / `factor_specs` / `buy` 或 `buy_conditions` |
| 出场 | 离场路径与优先级 | `sell`/`target_value=0`/`sell_reasons`/`calc_conditions`（首条触发即止） |
| 仓位 | 等权/权重/目标市值、持仓上限 | `max_positions` 仅提示，策略自行控制仓位数 |
| 边界 | 缺数据、拒单、无信号、重复信号 | 空名单合法；`buy` 不加仓，`target_value` 可加仓并锁仓 |

空 `calc_conditions` 仍是完整策略（退出由 `sell`/`target_value` 表达）。当前引擎仅支持做多/空仓，无做空机制。

<a id="examples"></a>
## 示例索引

| 示例 | 展示能力 | 源码 |
| --- | --- | --- |
| L0 `bare_bones` | 过滤、评分、top_k、默认条件单 | [strategy.py](../strategies/examples/bare_bones/strategy.py) |
| L1 `rolling_ranker` | 成交感知、冷却、`buy_weights`、持有期条件 | [strategy.py](../strategies/examples/rolling_ranker/strategy.py) |
| L2 `target_allocator` | 目标市值、时间门控、减半仓 | [strategy.py](../strategies/examples/target_allocator/strategy.py) |
| L3 `condition_hunter` | 条件买入、自定义买卖 handler | [strategy.py](../strategies/examples/condition_hunter/strategy.py) |
| L4 `multi_model` | 多套因子投票、广度状态机、交易/因子域分离 | [strategy.py](../strategies/examples/multi_model/strategy.py) |
| `self_managed_time` | 买定时、卖随时 | [strategy.py](../strategies/examples/self_managed_time/strategy.py) |
| `self_managed_rank` | 排名阈值、逐仓持有期、历史查询 | [strategy.py](../strategies/examples/self_managed_rank/strategy.py) |

<a id="schedule"></a>
## 自管理调仓

`select()` 每日调用，非调仓日返回空买单即可。**严禁**用 `int(YYYYMMDD)` 相减算间隔（`20240201 - 20240122 = 79`），必须用决策日计数器或 `holding.holding_days`：

```python
def on_start(self, provider, first_date, end_date=None):
    super().on_start(provider, first_date, end_date)
    self._interval = int(self.config.get("rebalance_interval", 22))
    self._days_since = self._interval  # 初值 = interval 保证首日即调仓

def select(self, bars, account_snapshot, provider):
    self._days_since += 1
    if self._days_since < self._interval:
        urgent = [s for s in account_snapshot.holdings if self._needs_exit(s, bars.get(s, {}))]
        return {"buy": [], "sell": urgent}
    self._days_since = 0
    ...
```

- **时间门控**（固定间隔买 + 非调仓日紧急卖）vs **排名阈值**（有空位即补 + 排名跌出阈值且满持有期卖，见 `self_managed_rank`）。
- 冷却期：`on_fills` 真实 `SELL` 置 N，`on_tick` 每日 `-1`。注意：整池无 bar 日不调钩子，自建计数器为“有行情决策日”计数，引擎 `holding_days` 仍按交易日递增；需严格交易日间隔时用日历索引差。

<a id="composition"></a>
## 组合易错点

- **`buy_weights`**：是占 `total_value` 的绝对权重，非新买名单内相对比例——应对整个目标组合归一化后再取新买子集。
- **状态更新位置**：放 `on_tick`（且调用 `super().on_tick`），切勿放 `select` 的 early-return 之后。
- **部分减仓与条件单**：不要同日混用 `sell_shares` 与 `target_value`；主仓 `buy` 与备选 `buy_conditions` 的 symbol 必须分离；条件单未成交不自动顺延。

<a id="regime"></a>
## 市场状态与多套评分

用 `mean`/`group_mean` 构造广度并以 `materialize_only: true` 物化 → 在 `on_tick` 推进状态机 → 在 `select` 对多套 `factor_specs` 分别 `eval_factor_specs` 再按状态加权组合（所有子组合因子均需纳入 loader 闭包）。`factor_universe` 扩大截面计算域会改变排名含义，不自动提升信号质量。
