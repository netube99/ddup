# 策略接口与执行语义

[文档导航](index.md) · [五要素与模式](strategy_patterns.md) · [架构](../ARCHITECTURE.md#lifecycle) · [CLI](cli_and_research.md)

策略由 YAML 配置与 `btcore.strategy.Strategy` 子类组成（最小示例：[bare_bones](../strategies/examples/bare_bones/strategy.py)）；子类只需实现 `select()`。

按需阅读：[钩子](#hooks) · [select 协议](#select) · [YAML 与参数](#yaml) · [过滤](#filters) · [条件单](#conditions) · [撮合与执行](#execution) · [bar 与查询](#bars) · [Python API](#python-api)

<a id="hooks"></a>
## 声明属性与生命周期钩子

类变量声明默认值，YAML 或 `build_strategy` 传参可覆盖：

```python
class MyStrategy(Strategy):
    REQUIRED_FIELDS: list[str] = ["open", "high", "low", "close", "vol", "adj_factor"]
    FACTOR_SPECS: list[dict] = []      # [{name, weight, ascending, materialize_only}]
    FILTER_RULES: dict = {}
    CONDITION_FACTORS: set[str] = set() # calc_conditions 读但不参与评分的因子（加载期交叉告警）
```

- `REQUIRED_FIELDS`：声明 `select()`/`on_tick()` 命令式访问的扩展列（如 `turnover_rate`、`pe_ttm`），否则 preload 列裁剪后 `KeyError`；基础契约列与 `FACTOR_SPECS` 闭包自动保留。
- `FACTOR_NODES` / `MODEL_SPECS` 由 `strategy_loader` 挂接，用户不手设。
- `on_start(self, provider, first_date, end_date=None)`：回测前调一次。覆盖时**必须**调用 `super().on_start(...)`（构建 `self._filter`；漏调会在 `filter_bars()` fail-fast），并在此注册自定义条件单 handler、初始化状态。
- `on_fills(self, trades, provider)`：`select` 前调用，传入当日真实成交 `list[Trade]`（首日前预跑以空列表调用；`Trade` 字段见 `btcore.types.Trade`，与 [结果事件](results_analysis.md#events) 同源）。
- `on_tick(self, bars, snapshot, provider) -> dict | None`：`on_fills` 后、`select` 前调用。覆盖时**必须**调用 `super().on_tick(...)`（触发 `ConditionBuilder.prune()` 清理已平仓 trailing 锚点）。可返回 `{"buy_conditions": [...]}`（**仅允许此键**，返回 `buy`/`sell`/`target_value` 抛 `ValueError`），与 `select` 结果合并校验。
- `get_universe(self, provider, start, end)` / `get_factor_universe(...)`：返回交易域/因子域 `list[str] | None`（`None` = 全市场 / 沿用交易域）；未覆盖时 loader 按 `filter_rules.{index,factor}_universe` 自动生成。

<a id="select"></a>
### `select(self, bars, account_snapshot, provider)` → dict

**必须实现。** 有 bar 决策日与首日前一交易日调用（整池无 bar 不调）。`bars` 为 `{symbol: bar_dict}`（保证含 `trade_date`）；`account_snapshot` 含 `cash`、`holdings`（深拷贝）、`trades`、`total_value`。返回空名单 `{"buy": [], "sell": []}` 合法。

| 键 | 类型 | 语义 |
| --- | --- | --- |
| `buy` | `list[str]` | 买入名单（已有持仓自动跳过） |
| `sell` | `list[str]` | 卖出名单（默认清仓） |
| `buy_weights` | `dict[str, float] \| None` | 占 `total_value` 的资金权重，每项 ∈ (0, 1] 且和 ≤ 1，键须与 `buy` 精确一致；`None` 等权 |
| `sell_shares` | `dict[str, int] \| None` | 部分减仓正整数股数，键 ⊆ `sell` 且 ≤ 当前持股 |
| `sell_reasons` | `dict[str, str] \| None` | 覆盖手动卖出 `trigger`（缺省 `"MANUAL"`），非空字符串，键 ⊆ `sell` |
| `buy_conditions` | `list[dict] \| None` | T+1 盘中条件买单列表（见 [条件买入](#buy-conditions)） |
| `target_value` | `dict[str, float] \| None` | 目标市值（`0` 清仓，未列不动，值 ≥ 0 有限数）；与 `buy`/`sell`/`buy_conditions` 同日互斥 |

**决策期校验（违规即 `ValueError`）**：`buy ∩ sell` 非空；`target_value` 与 `buy`/`sell`/`buy_conditions` 同现；`buy_conditions` 与 `buy`/`sell` 的 symbol 重叠；名单含非/空字符串或重复；`buy_weights`/`sell_shares`/`sell_reasons` 越界或键不匹配；条件单缺必填键、`price`/`value`/`shares` 非正、`value`/`shares` 未二选一、或 `type` 未注册。

### `calc_conditions(self, symbol, entry_price, bar, holding_days)` → list[dict]

**可选覆盖。** 每日对每个持仓调用，默认委托 `self._cond.calc(...)`。按列表顺序评估，首条触发成交后停止；未注册 `type` 或缺 `required_keys` 当日报错。

<a id="yaml"></a>
## YAML 配置

顶层键：`strategy`（必填，`"module.path:ClassName"`）、`name`、`config`、`factor_specs`、`filter_rules`、`conditions`（合并进 `config["conditions"]`）、`factor_library`（相对策略 YAML 目录，默认 `factors/library.yaml`）、`models`（见 [ml_guide.md](ml_guide.md#configuration)）。

<a id="config"></a>
### `config` 引擎参数

以下键均可选；其余自定义键经 `self.config.get(...)` 自由读取。

| 键 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `initial_capital` | `float` | `1000000` | 初始资金（元） |
| `max_positions` | `int` | `20` | 预算分母与提示上限；超限仅记 INFO 不拦截 |
| `slippage_ticks` | `int` | `2` | 手动买卖滑点 tick 数（1 tick = 0.01 元，非负整数） |
| `condition_slippage_ticks` | `int \| None` | `None` | 条件单（含条件买）独立滑点；`None` 沿用 `slippage_ticks` |
| `execution_price` | `str` | `"open"` | 手动单成交价：`"open"` 或 `"close"` |
| `commission_rate` | `float` | `0.00015` | 佣金费率 |
| `min_commission` | `float` | `5.0` | 最低佣金（元） |
| `stamp_tax_rate` | `float` | `0.0005` | 卖出印花税费率 |
| `transfer_fee_rate` | `float` | `0.00001` | 过户费费率 |
| `benchmark` | `str \| None` | 自动推导 | `None` 时单指数 `index_universe` 取该指数，否则 `000300.SH`；`""` 无基准 |
| `quiet_skips` | `bool` | `False` | `True` 时跳过告警降级为 DEBUG |
| `order_volume_ratio` | `float \| None` | `None` | 单笔股数上限 `int(vol(手) × ratio) × 100`，取值 `(0, 1]` 或 `None` |
| `ml_log` | `str` | — | `"full"` 落盘全截面 ML 分数，缺省仅决策相关标的 |

<a id="factors"></a>
### `factor_specs`

列表项 `{factor, weight: 1.0, ascending: false, materialize_only: false}`（规范化为 `name`）。引用的因子必须在因子库存在；参与评分条目权重和须 > 0；`materialize_only: true` 仅物化不参与 `eval_factor_specs` 评分。

<a id="filters"></a>
### `filter_rules`

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `exclude_st` | `bool` | `False` | 排除当日 ST（需 `st_symbol`） |
| `exclude_new_stock` | `bool` | `False` | 排除 `[start-60d, end]` 内上市的预加载名单（需 `listing_date`） |
| `exclude_loss` | `bool` | `False` | 排除亏损股（`eps < 0`，缺 `eps` 时回退 `pe_ttm <= 0`） |
| `exclude_boards` | `list[str]` | `[]` | 排除板块：`"BJ"` / `"688"` / `"300"` / `"301"` |
| `exclude_industries` | `list[str]` | `[]` | 排除行业名（需 `industry_name`） |
| `min_price` | `float` | `0.0` | 最低收盘价 |
| `index_universe` | `list[str]` | — | 交易域白名单（多指数并集，只控入场不强卖持仓） |
| `factor_universe` | `list[str]` | — | 因子计算域（可宽于交易域；缺省沿用交易域） |

未知键告警忽略；`index_universe`/`factor_universe` 须为非空字符串列表（传字符串报错）；`StockFilter` 由策略在 `select()` 显式调用 `self.filter_bars(bars, date_str)`。能力缺失行为见 [backend_guide.md](backend_guide.md#failure-modes)。

<a id="condition-config"></a>
### `conditions` 配置

```yaml
conditions:
  stop_loss_pct: 0.06    # (0, 1) → STOP_LOSS at entry_price * (1 - pct)
  take_profit_pct: 0.25  # (0, 1) → TAKE_PROFIT at entry_price * (1 + pct)
  trailing_pct: 0.08     # (0, 1) → TRAILING_TP at peak_close * (1 - pct)
  model_exit:            # [{model, threshold: 0.5}]，model 须已在 models 声明
    - {model: tb_guard, threshold: 0.6}
```

未知键或越界加载期 `ValueError`。由 `ConditionBuilder` 依序生成止损 → 止盈 → trailing → `model_exit` 条件单。

<a id="conditions"></a>
## 条件单

**内置离场触发规则**（按列表顺序首条成交即止）：

| 类型 | 开盘越过 | 盘中越过 |
| --- | --- | --- |
| `STOP_LOSS` / `TRAILING_TP` | `open <= price` → 按 `open` | `low <= price` → 按 `price` |
| `TAKE_PROFIT` | `open >= price` → 按 `open` | `high >= price` → 按 `price` |
| `ML_EXIT` | 次日 `open` 成交（`open` 非法跳过） | — |

<a id="buy-conditions"></a>
### 条件买入

`select()` 或 `on_tick()` 返回 `buy_conditions` 列表项：`{symbol, type, price, value | shares}`（`value`/`shares` 二选一，T 声明 T+1 单日有效）。内置：`LIMIT_BUY`（`open <= price` 按 `open`，否则 `low <= price` 按 `price`）、`BREAKOUT_BUY`（`open >= price` 按 `open`，否则 `high >= price` 按 `price`）。已持有跳过，遵守全部撮合护栏，使用 `condition_slippage_ticks`。

<a id="custom-conditions"></a>
### 自定义 handler

在 `on_start()` 中进程级注册，返回 `(executed: bool, fill_price: float, log_params: dict)`，其 `fill_price` 仍经过全部撮合护栏：

```python
from btcore.match.conditions import register_condition_handler, register_buy_condition_handler
register_condition_handler("MY_EXIT", lambda holding, cond, bar: (True, bar["open"], {}), required_keys={"price"})
register_buy_condition_handler("MY_BUY", lambda order, bar: (True, bar["open"], {}))
```

<a id="execution"></a>
## 撮合与执行护栏

- **手动单**（`MANUAL`）：按 `execution_price` 成交；等权按 `min(total_value / max_positions, cash / 剩余待买数)`，加权按 `min(total_value × weight, cash)`；已持仓跳过。
- **目标市值**（`TARGET`）：先卖后买释放现金；`target=0` 清仓（含零股，不受整手与量 cap 限制）；加仓按加权均价更新成本并锁仓一日。
- **滑点与价格**：买 `+n` tick、卖 `-n` tick；先验原价再验滑点后价，触及涨跌停或非正跳过（现金/持股不变）。
- **费用与仓位**：佣金 `max(turnover × rate, min_commission)` + 卖出印花税 + 过户费；买入与非清仓减仓按 100 股向下取整，除 `target=0` 清仓外成交股数（含 `order_volume_ratio` 截断后）不足 100 股跳过；现金不足跳过不缩股。
- **涨跌停**：`fill_price >= up_limit` 不买、`fill_price <= down_limit` 不卖；涨跌停无法判定时买卖均跳过（推导幅度：主板 10%、创业板 2020-08-24 起/科创板 20%、北交所 30%）。
- **T+1 与无 bar**：买入当日 `locked=True`（跳过当日条件卖），次日解锁。单票无 bar 跳过订单且不顺延；整池无 bar 仍做公司行为、以 `last_price` 估值、`holding_days+1` 与解锁，清空 pending/条件单，不调决策钩子。
- **公司行为边界**：除权日同步缩放 `entry_price` 与 `ConditionBuilder` trailing 锚点；除息日停牌（无 bar）分红照常入账但不做价格缩放；红利税按除息日持仓时长预扣（≤30d 20% / ≤365d 10% / >365d 0%），卖出不二次调税。

<a id="bars"></a>
## bar 字段与历史查询

`bar` 包含：9 个契约列（`vol` 为手）、5 个派生列（`*_hfq`、`pct_chg`）、`FACTOR_SPECS` 闭包因子列、按需伪列（`industry`/`log_mktcap`/`idx_ret`）、`ml_<model>` 分数列及 `REQUIRED_FIELDS` 扩展列。

`provider.get_historical_bars()` / `get_benchmark_returns()` 均受锚点钳制（不含锚点当日，`lookback_days` 为日历天）；`attach_bars` 后只可查预载范围，返回切片勿原地修改；直访 `.backend` 不受保护。

<a id="python-api"></a>
## Python 调用与工具

```python
from btcore.engine import Engine
from btcore.provider import DataProvider
from btcore.strategy_loader import load_strategy

engine = Engine(load_strategy("strategies/my_strategy/config.yaml"), DataProvider(backend), db_path="results/run.duckdb")
result = engine.run("20240101", "20240630")
# result keys: account_daily, trade_log, statistics, benchmark_nav, benchmark_code
```

<a id="holding"></a>
- **`Holding`**（`btcore.types.Holding`，`snapshot.holdings` 为深拷贝）：`symbol`, `shares`, `entry_date`, `entry_price`（除权/加仓调整后）, `cost`, `last_price`, `holding_days`, `conditions`, `locked`。
- **常用工具**：`bars_to_df(bars)`、`eval_factor_specs(df, specs) -> (factor_df, score)`（空 specs 全 1.0）、`ConditionBuilder(rules).calc/prune`、`StockFilter(backend, start, rules, end).filter(bars, date)`、`build_strategy(cls, config, *, factor_specs=None, filter_rules=None, factor_library=None, models=None, strategy_dir="")`。
