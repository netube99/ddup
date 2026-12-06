# ddup 架构与设计契约

本文说明模块分层、执行生命周期与跨模块不变式。接口字段见 `docs/` 各专题指南；目录归属见 [development.md](docs/development.md#layout)；反腐规则由 `scripts/check_anticorrupt.py` 强制执行。

<a id="layers"></a>
## 分层与扩展点

```mermaid
flowchart TD
    CLI["scripts: CLI"] --> Research["research: 研究与实盘工具"]
    CLI --> Engine["btcore.engine: 编排"]
    Engine --> Provider["DataProvider: 查询锚点"]
    Provider --> Backend["DataBackend / GenericSQLBackend"]
    Adapter["adapters: 用户映射"] --> Backend
    Strategy["strategies: 用户策略"] --> ABC["Strategy / strategy_tools"]
    Engine --> ABC
    Engine --> Factors["factors: 表达式/规划/物化"]
    Engine --> ML["ml: 契约/训练/推理"]
    Engine --> Match["match: manual / conditions / core"]
    Engine --> Support["corporate / costs / limits / stats / database"]
    ML --> Factors
```

内核不 import 用户层（`adapters/`、`factors/`、`strategies/`）；用户层声明数据与意图，引擎负责通用机制。

| 层/核心符号 | 职责与设计理由 |
| --- | --- |
| `engine.Engine.run/prepare/step/compute_pending` | 拆分准备、撮合、决策，使回测与实盘回放共享语义 |
| `provider.DataProvider` / `backend.DataBackend` / `generic_sql.GenericSQLBackend` | 锚点防前视；强制行情/日历/分红三接口，可选能力鸭子探测；表单编译+列裁剪 |
| `strategy_loader` / `strategy.Strategy` / `strategy_tools` / `filters` | YAML 统一装配；声明式钩子；排名/条件单/过滤工具 |
| `factors.{expr,ops,library,plan,cse}` | numexpr + AST 白名单双路径、固定算子表、DAG 闭包、两路物化与 CSE |
| `ml.{spec,dataset,runtime,labels,trainer,export,conditions}` | meta 锁定特征与 scaler、panel/holding 推理、训练与回测同源特征 |
| `match.{manual,conditions,core}` / `corporate` / `limits` / `costs` / `slippage` | 普通单与条件单互不依赖，共享撮合原语；显式分红事件调整 |
| `stats.calculate_statistics` / `database` / `types` / `constants` | 纯函数统计；多 run DuckDB 与显式事务；零依赖共享类型 |

<a id="lifecycle"></a>
## 执行生命周期

`run`：重置账户 → `prepare` → 写 running run → 前一交易日预计算信号 → 逐交易日 `step` → 统计、`completed`、终态 `holdings`。准备阶段失败不写 `runs`；运行失败标 `failed`；整窗无行情报错。

`prepare` 顺序：取日历并设首日前一交易日锚点 → 调 universe 钩子 → 建因子计划与 warmup（批量取数时暂解锚）→ 校验契约列、派生 `hfq`/`pct_chg`、附伪列、两路因子物化 → panel 模型推理 → 按交易域裁切（保证截面变换在因子域完成）→ 恢复锚点、`attach_bars`、`on_start`。

```text
T 日 step（显式 DuckDB 事务；异常恢复内存状态）
  公司行为 → 同步 trailing 锚点
  → target 调仓（先卖后买） 或 manual_sell → manual_buy
  → 条件卖 → 条件买（可用当日卖出释放现金）
  → 收盘估值与写库
  → compute_pending(T)：锚定 provider → holding_days+1 & 解锁
      → holding 模型注入 → on_fills → on_tick → select
      → 合并校验订单 → 每持仓 calc_conditions
  → 可选 ML 分数 / debug 快照
T+1 日执行 T 日 pending
```

- T+1 锁仅在当天撮合生效；收盘决策解锁不会引发当日二次撮合。
- 首日预计算也会以空成交调用 `on_fills` 并运行 `on_tick`/`select`，不可假设首次 `on_tick` 即回测首日。
- DuckDB 的 `with conn` 是关闭连接而非事务；事务必须显式管理，且不回滚外部副作用。

<a id="contracts"></a>
## 跨模块契约与边界

| 契约 | 语义与边界 |
| --- | --- |
| 日期与网格 | `YYYYMMDD` 字符串；`MultiIndex(trade_date, symbol)`；`vol` 为手，持仓为股 |
| 价格体系 | 成交/成本/估值用裸价；价格因子/排名用 `*_hfq`；`Trade.price` 含滑点，`turnover` 为滑点前名义额 |
| 信号与无 bar | T 决策 T+1 撮合；条件单单日有效，拒单不自动顺延。单票缺 bar 跳过；整池无 bar 仍公司行为/结算/计日解锁，清 pending/条件单，不调钩子 |
| 前视与边界 | 因果物化 + provider 锚点（`get_historical_bars`/基准不含锚点当日；未来分红空）。直访 `.backend` 不受拦截；后端公告对齐、静态行业与指数快照质量需单独核验 |
| 显式 vs 可选 | 声明的必需列、因子、表单引用、模型契约缺失 fail-fast；ST/行业/新股/成分/基准缺失告警软回退 |
| 财报与域 | 财报/事件由数据层按公告可得日对齐日频；`factor_universe` 可宽于交易域（物化后裁切）；`StockFilter` 逐日过滤不等价于物化前逐日 PIT |
| 持仓与公司行为 | `max_positions` 仅作预算/日志提示，不强制拦截；公司行为仅由分红表驱动，不用 `adj_factor` 跳变猜测 |
| 结果库 | 多 run 累积，`config_json._run_manifest` 记录版本化身份（详见 [results_analysis.md](docs/results_analysis.md#schema)）；`holdings` 仅存终态快照、无 `run_id` |

<a id="factor-design"></a>
## 两路因子物化

主面板只加载交易/因子域所需列，广度面板加载全市场窄列。`mean`/`group_mean` 坍缩节点在全市场求值后按网格投影回主面板（保留后置 `where` 的 NaN）；两侧共同依赖的截面节点各自在所属域求值。CSE 合并相同 `(expr, where)` 并提取重复非坍缩子树，不改写 `where`、不跨域偷换。`compute_breadth` 按块查库但保留完整原始历史前缀以保证滚动精度，内存随区间增长（非 O(chunk)）。细节见 [factor_library.md](docs/factor_library.md#materialization)。

<a id="ml-live-design"></a>
## ML 与实盘 V2 复用

- **ML**：scope 由是否含账户态特征推导（无 → panel 于 preload 生成 `ml_<name>`；有 → holding 于决策点注入 bar）。训练与推理共用物化函数与账户态公式，meta 锁定特征序/scaler/版本；分数解释权归策略（[ml_guide.md](docs/ml_guide.md)）。
- **实盘 V2**：券商快照为账户事实（`research/live_account`），策略会话从启用边界确定性重放产出只读预览（`research/live_strategy`，不 pickle 对象），计划层管理预算/依赖/订单状态机与原子回报（`research/live_plan`）。操作手册见 [live_guide.md](docs/live_guide.md)，验收契约归档于 [live_redesign.md](docs/reviews/2026-10-24/live_redesign.md)。
