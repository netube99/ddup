# 因子定义与物化

[文档导航](index.md) · [因子研究](factor_research.md) · [策略评分](strategy_guide.md#factors)

因子为纯 YAML 数据，默认库 `factors/library.yaml`（模板：[library.yaml.template](../factors/library.yaml.template)，策略本地库可用 `factor_library: factors.yaml`）。引擎不内置具体因子，无运行时注册机制。

按需阅读：[定义](#definition) · [表达式与布尔计分](#expressions) · [算子](#operators) · [数据列](#columns) · [DAG 与窗口](#dag) · [物化域与 CSE](#materialization) · [Python API](#api)

<a id="definition"></a>
## 定义与校验

```yaml
factors:
  mom20:   {expr: "roc(close_hfq, 20)", description: "20日后复权动量"}
  vol20:   {expr: "std(roc(close_hfq, 1), 20)"}
  quality: {expr: "mom20 / (vol20 + 0.001)", where: "vol20 > 0"}
```

- `expr` 必填；`where` 为求值后掩码（False/0/NaN 置 NaN，不删行；参与闭包与窗口推导，不参与 CSE 子树提取）。
- 加载期拒绝重复键、缺 `expr`、非法语法、依赖环及保留名（`open/high/low/close/vol/amount/adj_factor/pre_close/up_limit/down_limit/*_hfq/pct_chg/idx_ret/log_mktcap/industry` 及全部 21 个算子名）。
- 表达式内未知标识符视为后端扩展列，取数或求值期才暴露缺失；删除已有因子前需查策略、本地库与模型 meta。

<a id="expressions"></a>
## 两条表达式路径

| 路径 | 求值器 | 语法与限制 |
| --- | --- | --- |
| 无函数调用 | `pandas.eval` / `numexpr` | 逐行算术、比较、`and/or`、`&/\|`、`not`、链式比较 |
| 有函数调用 | 固定算子表 + AST 白名单 | 算子位置传参、算术、比较、`and/or`；**不支持** `&/\|`、`not`、链式比较、关键字参数、属性/下标 |

窗口参数须为正整数字面量，`winsorize` 分位须 ∈ `(0, 0.5)`。`where` 沿用 `expr` 路径：纯 `expr` 配含算子 `where` 加载期报错。

<a id="boolean-score"></a>
### 布尔计分

纯表达式中布尔加法可能按 OR 求值，计数**必须显式 `* 1`**：

```yaml
ema_bullish:
  expr: "(ema_5 > ema_20) * 1 + (ema_20 > ema_60) * 1 + (ema_60 > ema_250) * 1"
```

算子路径比较输出 0/1；布尔组合按 `!= 0` 判定，NaN 不等价于 False。

<a id="operators"></a>
## 算子参考（21 个固定算子）

输入输出对齐 `(trade_date, symbol)`；TS 按 symbol 滚动，截面按 `trade_date`；`abs/log` 为逐元素变换。

| 算子 | 签名 | 语义 | 窗口开销 |
| --- | --- | --- | --- |
| `delay` | (x, n) | n 行前值 | n |
| `delta` | (x, n) | x − delay(x, n) | n |
| `roc` | (x, n) | x / delay(x, n) − 1，基数 0 → NaN | n |
| `ma` | (x, n) | 简单移动平均 | n−1 |
| `ema` | (x, n) | `span=n, adjust=False` | 3n−1 |
| `std` | (x, n) | 样本滚动标准差 | n−1 |
| `sum` | (x, n) | 滚动和（可计 0/1 事件） | n−1 |
| `max` | (x, n) | 滚动最大值 | n−1 |
| `min` | (x, n) | 滚动最小值 | n−1 |
| `corr` | (x, y, n) | 滚动相关，分母 0 → NaN | n−1 |
| `beta` | (x, y, n) | x 对 y 含截距回归斜率 | n−1 |
| `resid_std` | (x, y, n) | 回归残差总体标准差（负浮点方差截 0） | n−1 |
| `abs` | (x) | 绝对值 | 0 |
| `log` | (x) | 自然对数 | 0 |
| `rank` | (x) | 当日百分位排名 `(0, 1]` | 0 |
| `zscore` | (x) | 当日 `(x−mean)/std`，`std=0` → NaN | 0 |
| `winsorize` | (x, p) | 截面裁剪至 `[p, 1−p]` 分位 | 0 |
| `group_rank` | (x, g) | 当日组内百分位 | 0 |
| `neutralize` | (x, g, size) | 当日行业哑变量 + size + 常数 OLS 残差 | 0 |
| `mean` | (x) | 当日全市场截面均值（广播每行） | 0 |
| `group_mean` | (x, g) | 当日组均值（映射组内每行） | 0 |

**关键陷阱**：普通滚动未满窗为 NaN（EMA 除外），且按标的已有行计数（停牌缺行不补日历）；`neutralize` 缺行业值的行哑变量为 0 而非剔除，样本数 ≤ 列数当日全 NaN；`corr/beta/resid_std` 用闭式矩实现，对 `amount`/`total_mv` 等大数列存在数值消去，须先做 `rank`/`zscore`/`roc` 缩放。

<a id="columns"></a>
## 数据列与量纲

- **契约/派生**：9 个契约列（`vol` 手）+ 引擎派生 `*_hfq = 裸价 × adj_factor`、`pct_chg = (close − pre_close) / pre_close`（小数）。价格趋势与排名用 `*_hfq`；成交额/换手/市值保留各自量纲（单位由后端定义，作比前核对，见 [backend_guide.md](backend_guide.md#alignment)）。
- **按需伪列**：`industry`（需 `get_stock_industries`）、`log_mktcap = log(total_mv)`（自动补请求 `total_mv`）、`idx_ret`（需基准行情与 `benchmark`）。

<a id="dag"></a>
## DAG、窗口与评分

名称引用构成 DAG 按拓扑序求值；基础列窗口 1，分支取最大、依赖累加（如 `std(roc(close_hfq, 1), 20)` 需 21 行）。主面板 warmup 为 `max(365, int(rows × 1.5) + 10)` 日历天，广度面板同用闭包最大窗口换算（无 365 天地板）。`factor_specs` 只按名引用；`eval_factor_specs` 做截面百分位加权（`ascending=false` 大值优先）。

<a id="materialization"></a>
## 计算域、坍缩与 CSE

| 路径 | 计算域 | 输出 |
| --- | --- | --- |
| 引擎主面板 | `factor_universe`（缺省为交易域并集） | 因子列，物化后裁回交易域 |
| 引擎广度面板 | 全市场窄列 + 独立 warmup | 坍缩节点投影回主面板（保留 `where` NaN） |
| `compute_factors` | 调用方传入 `df` | 与 `df` 同索引 DataFrame，不自动取数/附伪列 |
| `compute_breadth` | 自动流式查全市场（carry 保留完整前缀） | 日频标量 Series；`group_mean` 为各行业组均值等权平均 |

- `group_mean(x, industry)` 在引擎保留组间差异，`compute_breadth` 与 `factor_eval.py` 将其压为日频标量（跳过截面评估）；行业排序研究应保留分组面板。
- CSE 合并相同 `(expr, where)` 并提取重复非坍缩子树（不改写 `where`、不跨域偷换）；`validate_materialization` 对缺列/全 NaN 告警但不自动补数。

<a id="api"></a>
## Python 入口

`from btcore.factors.library import load_library, resolve_spec, resolve_closure, compute_factors, compute_breadth`；引擎/训练共用物化入口在 `btcore.factors.plan`（`build_factor_plan`、`materialize`、`ensure_pseudo_columns`、`derive_fields`）。
