# AGENTS.md — ddup

A 股个股日频量化研究与回测引擎（Python 3.12+ / uv / DuckDB）。
只加载当前任务所需入口；不预读无关文档或全部 skills。

## 按需路由

| 任务 | 先读 |
| --- | --- |
| 全站导航与 Skill 路由 | [docs/index.md](docs/index.md) |
| 分层、生命周期、跨模块契约 | [ARCHITECTURE.md](ARCHITECTURE.md) |
| 开发环境、目录归属、同步检查 | [docs/development.md](docs/development.md) |
| 数据后端接入、对齐与失败模式 | [docs/backend_guide.md](docs/backend_guide.md) |
| 因子定义、算子、物化域 | [docs/factor_library.md](docs/factor_library.md) |
| 策略接口、YAML、条件单与撮合 | [docs/strategy_guide.md](docs/strategy_guide.md) · [模式](docs/strategy_patterns.md) |
| ML 模型声明、训练与消费 | [docs/ml_guide.md](docs/ml_guide.md) |
| CLI、因子研究与结果分析 | [docs/cli_and_research.md](docs/cli_and_research.md) · [研究](docs/factor_research.md) · [结果](docs/results_analysis.md) |
| 实盘 V2 账本操作 | [docs/live_guide.md](docs/live_guide.md) |
| 有边界审查、门禁与核查矩阵 | [docs/review_protocol.md](docs/review_protocol.md) · [backlog](docs/review_backlog.yaml) |

## 全局硬约束

- **核心契约**（详见 [ARCHITECTURE.md](ARCHITECTURE.md#contracts)）：日期 `YYYYMMDD`；面板 `MultiIndex(trade_date, symbol)`；裸价用于撮合/成本/估值，`*_hfq = 裸价 × adj_factor` 用于价格因子/排名；T 决策 T+1 撮合（买入当日锁仓，不可当日条件卖；首日由前一交易日播种）；整日无 bar 仍做公司行为/结算/持仓计日与解锁，清 pending 与条件单、不调钩子；整窗无行情报错。
- **因果与依赖**：历史查询经 `DataProvider` 锚点，不得绕过直查未来；财报/事件由数据层按公告可得日对齐；显式声明的列/因子/表单/模型契约缺失 fail-fast，可选能力缺失告警软回退。
- **资产与修改范围**：动手前检查 `git status`、[backlog](docs/review_backlog.yaml) 与[验收索引](docs/reviews/README.md)，保留用户已有改动。本机后端、因子库、私有策略/模型、研究状态、结果库、实盘账本**不是缓存**——未经授权不写/不覆盖，核验在副本执行。普通修改只检查 diff 与直接调用链，不自动开启全仓审查或优化。
- **架构与反腐红线**：以 `scripts/check_anticorrupt.py` 为准。强制单向依赖（`btcore` 不 import 用户层；`engine` 不被内核内部 import；`types/constants` 零依赖；`stats` 纯函数；`match/manual` 与 `conditions` 互不 import；`btcore/factors` 不依赖 infra；DuckDB-only；全局无环）。禁止重引入旧因子类层次/内置因子、`Holding.last_adj_factor`、Strategy 行为开关、策略自加载 ONNX。
- **缺陷与代码风格**：已确认 P0/P1 阻塞，P2/P3 登记不自动修（详见 [review_protocol.md](docs/review_protocol.md)）；计算修复先写独立期望的失败回归再最小改动，禁止靠静音/改阈值/伪造 waive 通过；同一问题两次修复失败即停并报告。Ruff E/F/I/N/W，100 列、双引号、类型标注，代码与注释不用 emoji。

## 验收命令

```bash
uv run python scripts/review_gate.py done --full
uv run ruff check btcore/ tests/ scripts/ research/ strategies/ factors/ adapters/
```

`done --full` 检查未决阻塞并跑反腐、skill 同步与全量 pytest；Ruff 另跑。最终分别报告范围、阻塞/非阻塞项、实际检查结果及未验证范围（自动检查、独立计算抽样、真实券商对账三层互不替代）。

## 文档治理核心理念

1. **单一事实源**：契约、键表、命令只在一处维护，其余位置用显式锚点链接；代码、`--help` 与机械脚本已表达的，不在文档抄写。
2. **渐进披露**：本文件仅留全局硬约束与路由（控制 ≤ 70 行）；专题语义放 `docs/`，操作流程放 `.agents/skills/`；禁止把排障流水或专题细节塞进根文档。
3. **高密度写差异**：只写契约、边界、非显然陷阱与最小示例；用“模块 + 符号”定位源码，禁止行号与易漂移计数。
4. **活文档与归档分离**：已完成方案、阶段审查与私有研究笔记归档至 `docs/reviews/` 或 `docs/devlog/`，不滞留 `docs/` 顶层。
5. **同批同步、克制增量**：接口/CLI/默认值变更同批更新文档与 skill 并过 `scripts/check_skill_sync.py`；新增说明优先改写或精简既有段落，拒绝只增不减。
