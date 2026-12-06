# 数据后端接入指南

[文档导航](index.md) · [架构契约](../ARCHITECTURE.md#contracts)

引擎经 `btcore.backend.DataBackend` 消费数据。两条路径：**A) 填表法**（子类化 `GenericSQLBackend`，适用 DuckDB 或经 DuckDB 挂载的 SQLite/CSV/parquet）；**B) 手写实现**（子类化 `DataBackend`，适用内存/API 等非 DuckDB 源）。

按需阅读：[快速开始](#quickstart) · [填表法](#form) · [异构连接注入](#attach) · [手写后端](#custom) · [财报与事件对齐](#alignment) · [能力缺失与 fail-fast](#failure-modes) · [语义边界](#semantic-boundaries)

<a id="quickstart"></a>
## 快速开始与后端切换

推荐搭配 [tushare_db](https://github.com/netube99/tushare_db)（2000 积分凑齐必需数据；`stock_st` 需 3000 积分）。

```bash
cp -n adapters/tushare.py.template adapters/my_backend.py
# 修改 _DEFAULT_DB_PATH 与表单位置后校验：
uv run python -c "from adapters.my_backend import TushareBackend; print(TushareBackend().get_calendar('20240101', '20240131')[:5])"
```

- CLI 默认 `adapters.tushare:TushareBackend`，设置 `DDUP_BACKEND=module:Class` 可全局切换（所有经 `research.cli_common.make_provider()` 的入口遵守）。
- 追溯标识：可选在 backend 上设置稳定字符串 `self.snapshot_id` 写入运行清单；`GenericSQLBackend` 缺省记录路径/大小/mtime（弱身份），手写后端未暴露时记 `unknown`。

<a id="form"></a>
## 填表法（`GenericSQLBackend`）

子类化 `btcore.generic_sql.GenericSQLBackend` 传入表单 dict 与数据源（`db_path` 或 `conn` 二选一，同时传或都不传在初始化期报错）：

```python
from btcore.generic_sql import GenericSQLBackend

class MyBackend(GenericSQLBackend):
    def __init__(self, db_path: str = _DEFAULT_DB_PATH):
        super().__init__(MY_FORM, db_path)
```

### 表单键规范

- **索引键（必填，只填列名不带表名）**：`"symbol": "ts_code"`、`"date": "trade_date"`。单表例外在 `tables` 节覆盖。
- **位置值格式**：`"表名.字段名"`，或 ATTACH 场景三段式 `"库名.表名.字段名"`。VIEW 与表等价；表名/列名自动加双引号。
- **13 个必需位置（全部必填）**：

| 表单键 | 口径要求 | tushare 典型映射 |
| --- | --- | --- |
| `open`/`high`/`low`/`close` | 裸价（元），不复权 | `stk_factor_pro.open` 等（低积分可用 `daily.*`） |
| `vol` | 成交量，单位**手**（1 手 = 100 股） | `stk_factor_pro.vol`（或 `daily.vol`） |
| `adj_factor` | 后复权因子（引擎派生 `*_hfq = 裸价 × adj_factor`） | `stk_factor_pro.adj_factor`（或 `adj_factor.adj_factor`） |
| `pre_close` | **交易所除权口径**：除权日 `(前裸收 - 现金分红)/(1 + 送转)` | `stk_factor_pro.pre_close`（或 `daily.pre_close`） |
| `up_limit` / `down_limit` | 精确涨跌停价（元），不可 ±10% 近似 | `stk_limit.up_limit` / `down_limit` |
| `calendar_date` | 开市日 `YYYYMMDD`（须在 `tables` 过滤开市日） | `trade_cal.cal_date` |
| `dividend_ex_date` / `dividend_stk_div` / `dividend_cash_div` | 除权日 / 每股送转（10 送 3 → `0.3`）/ 每股现金红利（元）；**三空必须同表**且过滤实施态 | `dividend.ex_date` / `stk_div` / `cash_div` |

- **7 个可选能力（填了启用，不填关闭）**：

| 表单键 | 启用能力 | 数据要求 |
| --- | --- | --- |
| `st_symbol` | `exclude_st` | 日频快照表（当日有行 = 当日 ST；tushare 需 `filter: {"type": "ST"}`） |
| `industry_name` | `industry` 伪列、`exclude_industries` | 代码 → 行业名映射 |
| `listing_date` | `exclude_new_stock` | 上市日 `YYYYMMDD` |
| `index_code` + `index_member` | `index_universe` / `factor_universe` | **必须成对且同表**；快照可月频 |
| `benchmark_close` / `benchmark_adj_factor` | 基准统计、`idx_ret` | 基准收盘价；复权因子可选且不能脱离 `benchmark_close` |
| `benchmark_code` | 默认基准（字符串值，如 `"000300.SH"`） | 非表位置；引擎回测优先用策略 `config.benchmark` |

- **扩展字段 `extra_fields`**：`{canonical_name: "表.列"}`（如 `amount`、`turnover_rate`、`pe_ttm`、`total_mv`、`eps`、`net_mf_amount` 等，完整示例见 `adapters/tushare.py`）。不得占用引擎派生/保留名（`*_hfq`、`pct_chg`、`idx_ret`、`log_mktcap`、`industry`、`symbol`、`trade_date` 及表单顶层键）。隐式依赖：`exclude_loss` 依赖 `eps`（缺时回退 `pe_ttm <= 0`）；`log_mktcap` 强依赖 `total_mv`；策略命令式读取列需写入 `REQUIRED_FIELDS`。
- **表特例 `tables`**：仅支持 4 个子键（未知键或未被引用的表初始化期报错）：
  - `filter`（`{col: val}`，`None` 编译为 `IS NOT NULL`）与 `filter_sql`（原始 `WHERE` 片段）：仅适用日历 / 分红 / ST / 指数成分表。
  - `symbol`：任意已引用表的代码列覆盖。
  - `date`：panel / ST / 指数成分 / 基准表的日期列覆盖（对日历/分红表无效，应直接改 `calendar_date`/`dividend_ex_date`）。
- **拼表语义**：无主/副表之分，被引用表按 `(trade_date, symbol)` 键外并集拼成网格，缺行为 NaN。

<a id="attach"></a>
## 异构上游（`conn` 注入）

SQLite / CSV / parquet 可经 DuckDB 挂载后注入 `GenericSQLBackend(FORM, conn=conn)`；注入连接归调用方持有，`backend.close()` 只注销内部视图不关 `conn`（完整用例见 `tests/test_backend_attach.py`）：

```python
import duckdb
from btcore.generic_sql import GenericSQLBackend

# SQLite：ATTACH 后表单用三段式 "src.表名.字段名"
conn = duckdb.connect()
conn.execute("ATTACH 'his_data.db' AS src (TYPE SQLITE)")
# 或 CSV：在 VIEW 内统一清洗代码前导零、strftime(dt, '%Y%m%d') 与 CAST(NULL AS DOUBLE) AS up_limit
backend = GenericSQLBackend(FORM, conn=conn)
```

键列必须为 `VARCHAR` 且日期为 8 位 `YYYYMMDD`；`read_csv` 推断出的 `BIGINT`/`DATE` 会在初始化期被拒绝。

<a id="custom"></a>
## 手写实现 `DataBackend`

非 DuckDB 源子类化 `btcore.backend.DataBackend`（完整参考：`tests/test_foreign_backend.py` 的 `ForeignBackend`）。

**3 个必实现抽象方法**：

| 方法 | 签名与返回契约 |
| --- | --- |
| `query_bars` | `(symbols: list[str] \| None, start, end, columns: list[str] \| None = None) -> pd.DataFrame`；闭区间 `[start, end]`，`MultiIndex(trade_date, symbol)`，必含 9 个数据契约列（不含引擎派生 `*_hfq`/`pct_chg`）；`symbols=None` 全市场、`[]` 返回空面板；未知列名应 fail-fast |
| `get_calendar` | `(start, end) -> list[str]`；`[start, end]` 开市日升序 `YYYYMMDD` |
| `get_dividends_on_date` | `(date_str) -> dict[str, dict[str, float]]`；`{symbol: {"stk_div", "cash_div"}}`，无事件返回 `{}` |

**6 个可选鸭子类型能力方法**（`getattr` 探测，缺省软回退）：`get_benchmark_bars(code, start, end) -> DataFrame[hfq_close] | None`、`get_st_map(from_date) -> {date: {sym}}`、`get_stock_industries(ts_codes) -> {sym: industry}`、`get_recent_listings(cutoff_days=60, as_of=None) -> {sym}`、`get_index_members(index_codes, start, end) -> {date: {sym}}`、`backend_bar_columns() -> set[str]`（用于 preload 列协商）。

<a id="alignment"></a>
## 财报与事件的可得日对齐

- 引擎只做 `(trade_date, symbol)` 精确键拼接，不推断季度、不把公告自动转日频。数据层必须按公告可得时点对齐到交易日网格，不得按报告期提前暴露，也不得仅 `ann_date AS trade_date` 冒充已对齐。
- 非交易日/盘后公告须映射至下一开市日，一对多事件先按明确口径聚合为唯一键（如 `adapters/tushare.py` 通过内存库 `ddup_*_daily` 对齐 VIEW 映射至下一开市日并合并同日多条）。事件缺失与“未发生”须显式区分。
- **两仓分界原则**（上游镜像仓 × 本仓接入层）：无状态对齐/聚合（公告日→下一开市日、同日合并）归本仓 adapter VIEW；有状态日频物化（前向携带、过期、退出事件，如 `pension_float_daily`）归上游 refresh 脚本。

<a id="failure-modes"></a>
## 能力缺失与 fail-fast

- **fail-fast（加载/运行期直接 `ValueError`）**：表单缺失必需位/未知键/未引用表、物理表或列不存在、分红三空不同表、`index_code`/`index_member` 不成对、键列非 `VARCHAR`/`YYYYMMDD`、面板表或基准表 `(trade_date, symbol)` 重复键、非 DuckDB 文件（拒绝 `sqlite_scanner` 静默打开旧 SQLite）、因子显式引用不可用的 `industry`/`idx_ret`/`log_mktcap` 伪列、请求未声明的 `query_bars` 列。
- **告警软回退（可选能力缺失，回测继续）**：
  - `exclude_st` / `exclude_new_stock` / `exclude_loss` 默认关闭（未声明不告警）；显式开启但缺对应能力时告警一次并跳过（`exclude_loss` 缺整列由 `StockFilter` 告警；缺个别行由 `filters.audit_loss_coverage` 汇总告警并尝试 `pe_ttm <= 0` 回退）。
  - `exclude_industries` 缺 `get_stock_industries` 告警跳过；缺 `get_benchmark_bars` 基准对比为空。
  - `index_universe` 缺 `get_index_members` 时 preload 裁剪与 `StockFilter` 各告警一次；方法在但无快照时 preload 静默回退全市场、`StockFilter` 告警一次。`factor_universe` 仅走 preload 路径。

<a id="semantic-boundaries"></a>
## 数据语义边界

- 新股名单按 `[start-60 日历日, end]` 预加载并全窗固定排除，非逐日龄释放。
- 指数快照先查 `[start-45d, end]` 再回退全历史；早于首快照时 `StockFilter` 回退首期。
- `get_stock_industries` 无日期参数，属静态行业映射，非历史 PIT。
- 分红按实施事件归并：有 `end_date`/`ann_date` 时同报告期取最新公告，不同报告期同值去重、异值相加并告警；缺列按值去重、异值相加并告警。
- 初始化通过不代表单位与公告时点正确，需按 [review_protocol.md](review_protocol.md#data-probes) 抽样核验。
