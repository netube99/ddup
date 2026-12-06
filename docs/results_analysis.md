# 回测结果、回放与归因

[文档导航](index.md) · [CLI 参考](cli_and_research.md) · [核查矩阵](review_protocol.md#checklist)

分析须从具体 `db + run_id` 开始，先查 `runs.status`（`running`/`completed`/`failed`）。只读分析务必使用 `btcore.database.connect_result_db(path, read_only=True)`——严禁用 `init_backtest_db` 打开分析库（后者会清 `holdings`），SQLite 旧库会被显式拒绝。

按需阅读：[结果表](#schema) · [事件与净额](#events) · [统计](#statistics) · [交叉验证](#cross-validation) · [回放](#debug) · [报告 API](#reports) · [Brinson 归因](#attribution)

<a id="schema"></a>
## 结果库结构

多 run 按 `run_id`（sequence，可不连续）累积，SQL 查询须始终限定 `run_id`。完整 DDL 见 `btcore/database.py:SCHEMA_SQL`。

| 表 | 主键与核心列 | 说明 |
| --- | --- | --- |
| `runs` | `run_id` | `created_at`, `strategy`, `start_date`, `end_date`, `initial_capital`, `config_json`, `status`, `stats_json` |
| `account_daily` | `(run_id, date)` | `cash`, `total_value`, `daily_pnl`, `cumulative_pnl`, `initial_capital`, `n_holdings` |
| `trade_log` | `id` | `run_id`, `date`, `symbol`, `side`, `trigger`, `price`, `shares`, `turnover`, 各项费用与 `slippage_amount`, `net_amount`, `reason` |
| `holdings` | `symbol`（**无 `run_id`**） | 仅存最新 run 终态快照，每次初始化清空，不可查历史逐日持仓 |
| `debug_snapshots` | `(run_id, date)` | `snapshot_json`（仅 `Engine(debug=True)`） |
| `ml_predictions` | `(run_id, date, symbol, model)` | `score`（范围受 `config.ml_log` 控制） |
| `sweep_results` | `id`（无 `run_id` 外键） | `label`, `params_json`, `stats_json` |

**运行清单（`config_json._run_manifest`）**：新 run 保留顶层平铺配置键，并附加 `_run_manifest`（保留键，策略配置不可占用），记录生效引擎参数、因子规格/过滤/闭包、策略与引擎文件哈希、Git commit、关键依赖版本、已加载模型契约/哈希及数据源身份（有 `snapshot_id` 用之，否则路径/大小/mtime 标 `identity_strength="weak"`，未暴露标 `unknown`）。不支持序列化非有限浮点或自定义对象（写前 fail-fast）。注意：清单便于追溯，但**不构成完整可重放快照**（不含未提交工作区与全库快照）。

<a id="events"></a>
## 事件、金额与盈亏口径

| `side` | 含义与核算注意 |
| --- | --- |
| `BUY` / `SELL` | 真实模拟成交，计入交易笔数；`SELL.net_amount` 是正的卖出净回款，**不是利润** |
| `DIV` | 税后现金分红，`shares=0`，`net_amount` 为到账额 |
| `STK_DIV` | 送转，`shares` 为**送转后总股数**（重建持仓时设值而非累加），`net_amount=0`，`trigger="CORPORATE"` |
| `ADJUST` | 实盘衍生库现金审计行 |

- `price` 已含滑点；回测 `turnover` 为滑点前名义成交额（≠ `price × shares`）；重建现金时勿重复扣 `slippage_amount`。
- 常见 `trigger`：`MANUAL`、`TARGET`、`STOP_LOSS`、`TAKE_PROFIT`、`TRAILING_TP`、`ML_EXIT`、`CORPORATE` 及 `sell_reasons`/自定义 handler 类型名。
- 已实现回合盈亏须读 `stats_json.round_trip.trip_detail`（FIFO 配对：卖出净额 − 买入含费成本 + 分红，同日公司行为先于买卖），勿用 `trade_log` 的 `SELL.net_amount` 算胜率。

<a id="statistics"></a>
## 统计口径

`btcore.stats.calculate_statistics` 为纯函数（不读库），离线完整结果存 `runs.stats_json`：

- `total_return` / `annualized_return`：以 `initial_capital` 为分母，年化按 244 交易日。
- `sharpe` / `sortino` / `max_drawdown` / `calmar`：首日收益计入波动与胜率；最大回撤峰值包含初始资金且为非负幅度；`max_dd_unrecovered=True` 时 `max_drawdown_recovery_days` 为距期末计数而非已恢复耗时。
- `round_trip` / `sell_source` / `symbol_contribution`：回合胜率、卖出来源与个股归因（与 FIFO 同源）。
- `cost_breakdown` / `trading_friction` / `management_complexity` / `benchmark_compare`：费用拆解、年化磨损、执行负担、Alpha/Beta/IR/TE。
- `round_trip.summary.total_dividend_received`（已实现回合分红）vs `total_dividend_accrued`（含期末未平仓 lot 分红）。

<a id="cross-validation"></a>
## `cross_validate` 检查范围

`research/cross_validate.py` 退出码 = 发现问题数；筛查交易行为与经济性，不替代完整会计重建：

| 检查项 | 告警条件 |
| --- | --- |
| 触发类型分布 | 出现引擎固定集 ∪ 条件单注册表之外的 trigger（独立进程看不到策略自定义注册，降级 INFO） |
| 买卖平衡 / 同日冲突 | 卖/买比 > 3 或 < 0.3；同日同票既有 BUY 又有 SELL |
| 交易磨损/资金比 | 超动态阈值 `2 × 买入次数 × min_commission / capital + stamp_tax_rate + 分档上限`（≤5 万 3% 仅 INFO，≤50 万 1%，其余 0.5%） |
| 小单买入 | 资金 ≥ 10 万且 >50% 买入满足 `turnover × commission_rate < min_commission`（默认约 33333 元） |
| 交易频率 / 持仓上限 / 现金 | 日均成交 > 10 笔；最大持仓超 `config.max_positions`；存在负现金日 |

资金依次取 `--capital`、run 配置、1,000,000。高磨损不等于引擎算错，须逐条区分拒单、数据缺口与策略经济性。

<a id="debug"></a>
## Debug 回放

`run.py` 无调试开关，须以 Python 构造 `Engine(strategy, provider, debug=True, db_path=...)`，再用 `scripts/replay.py` 回放。快照含 `account`、`pending`（当日收盘生成的次日订单，非当日成交）、`holdings_detail`、`bars_subset`（展示因子列数有限）。

<a id="reports"></a>
## 报告 Python API

`from research.report import generate_report, generate_report_from_db, generate_compare_report, load_runs, build_compare_table`——只读加载、生成零依赖内联 SVG HTML；老 run 缺 `stats_json` 内存重算不改库。

<a id="attribution"></a>
## Brinson 行业归因

`research.attribution.brinson_attribute(db_path, provider_db, start, end, index_code="000300.SH", run_id=None)` 消费行情库（`index_member_all`、`sw_daily`、`index_weight`、`stk_factor_pro`、`trade_cal`）与结果库 `trade_log`，返回 `summary`（配置/选股/交互效应与 `unexplained`）、`industry_detail`、`daily`、`exposure_summary`。离线版 `brinson_attribute_from_files(result_db, industry_map, sw_returns, benchmark_weights, bars, run_id=1)` 消费 `scripts/dump_brinson_data.py` 导出的 parquet（注意 `run_id` 默认 1 而非最新）。

- **数据不足不抛异常**，返回含 `"error"` 键的 dict，调用方须先检查 `"error"` 与 `unexplained`。
- `summary.total_portfolio_return` 为逐日收益之和（非复利总收益）；基准权重快照向前填充（首快照前排除）；无行业映射或缺 bar 持仓计入 `unexplained`；离线 `bars` 起点须 ≤ run 起始日。
