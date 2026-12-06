# 因子研究与实验方法

[文档导航](index.md) · [因子机制](factor_library.md) · [CLI 命令](cli_and_research.md#factor-eval)

<a id="evaluation"></a>
## 因子评估口径

评估前固定：因子库版本、后端与窗口、股票池、缺失率、前瞻期与执行价口径。新因子可放策略本地库并通过 `--factor-library` 评估，不污染主库。CLI 参数见 [factor_eval.py](cli_and_research.md#factor-eval)。

- `--exec-price`：`close`（T 收 → T+h 收）vs `next-open`（T+1 开 → T+h 收）；两者均不含费用、涨跌停与仓位约束。
- `--universe` 用成分快照并集加载后按 PIT 过滤评估样本；引擎并非所有截面都先做逐日 PIT 裁切。
- 坍缩因子在 CLI 走 `compute_breadth` 口径并跳过截面 IC/分层（获取日频序列请直接调 Python `compute_breadth`）；普通因子嵌套引用坍缩节点在 CLI 会被拒绝。
- Q1 为最低因子值档；`ascending=true` 选小值；重叠 h 日分层累计曲线是研究统计，不等同独立回测净值。

<a id="api"></a>
## Python 评估 API

输入为同索引 `(trade_date, symbol)` 面板（`research.factor_eval`）：

```python
from research.factor_eval import calc_ic, summarize_ic, calc_layered_returns

close = bars_df["close_hfq"]
# 必须按 symbol 分组 shift；严禁在 date-major 面板上扁平 pct_change().shift() 跨票污染
fwd = close.groupby("symbol").shift(-5) / close - 1
ic, rank_ic = calc_ic(factor_df["mom20"], fwd)
summary = summarize_ic(rank_ic)
layers = calc_layered_returns(factor_df["mom20"], fwd, n_quantiles=5)
```

- `calc_ic(values, fwd)`：返回每日 `(Pearson, Spearman)` Series（有效样本 < 3 为 NaN）。
- `summarize_ic(ic)`：`ic_mean`/`ic_std`/`icir`/`ic_positive_ratio`/`n_days`。
- `calc_layered_returns(values, fwd, n_quantiles=5)`：档号 → 累计曲线。
- `calc_factor_corr(factor_df)`：每日截面 Pearson 相关均值矩阵。
- `calc_ic_decay(values, close_hfq, horizons)`：正整数 horizon 列表 → 衰减汇总表。

<a id="composite"></a>
## 多因子合成

```python
from research.composite import combine_factors, evaluate_composite
composite = combine_factors(factor_df, fwd, method="icir", window=60, horizon=5)
evaluation = evaluate_composite(composite, fwd, n_quantiles=10)
```

- `method`：`equal`（截面 zscore 等权）、`ic`（滚动 IC 均值）、`icir`（滚动 IC/std）；IC 类权重按绝对值归一化并 `shift(max(1, horizon))`。
- **防前视**：`horizon` 缺省 1，**必须等于实际前瞻期**（5 日收益配默认 1 会前视）。
- 输出为每日动态 zscore 合成序列，不同于策略 `eval_factor_specs` 的静态百分位权重；迁入策略时须对齐实时可得权重。

<a id="experiments"></a>
## 对照实验纪律

1. 固定对照：commit + diff、策略/因子/模型版本、数据窗口、资金与费用。
2. 写可证伪假设，优先单变量；先短窗验行为，再预留样本外/跨状态窗验稳健性（窗口拉长 ≠ 样本外）。
3. 寻找参数高原而非极值点；用交易明细核对磨损与容量。
4. `run.py` 需显式 `--out` 落盘；同一 DuckDB 串行写，并行实验分库。单次评估完成即交付，不自动无限探索。

<a id="state"></a>
## 跨轮研究状态

持续多轮研究时维护本机 `results/research_state.yaml`（沿用已有路径，不覆盖历史结论；无持续研究不新建）：记录 `baseline`（code/config/data/result）、`directions[]`（name/status/finding）、`current_direction`、`next_plan`、`round_log`。状态丢失可由 `runs.config_json`/`stats_json` 部分恢复，代码/数据变更后须重估基线可比性。
