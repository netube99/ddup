# ddup

A 股个股日频量化研究与回测引擎。用 YAML 定义因子，Python 表达交易意图，引擎负责因果物化、T+1 撮合、公司行为、费用与多 run DuckDB 记录。

[文档导航](docs/index.md) · [架构契约](ARCHITECTURE.md) · [开发指南](docs/development.md)

## 快速开始

需要 Python 3.12+ 与 `uv`（测试使用仓库 fixtures，无需行情库）：

```bash
uv sync --extra dev
uv run pytest tests/ -q
```

实际回测需准备本机后端与因子库（不随仓库分发；已有文件勿覆盖）：

```bash
cp -n adapters/tushare.py.template adapters/tushare.py
cp -n factors/library.yaml.template factors/library.yaml
```

按[后端指南](docs/backend_guide.md)填写数据库路径（默认 `adapters.tushare:TushareBackend`，可用 `DDUP_BACKEND=module:Class` 切换；支持 [tushare_db](https://github.com/netube99/tushare_db)）：

```bash
uv run python scripts/run.py strategies/examples/bare_bones/config.yaml \
  --start 20240603 --end 20240628 --out results/first.duckdb --no-report
uv run python scripts/cross_validate.py results/first.duckdb --run-id 1
uv run python scripts/report.py results/first.duckdb --run-id 1 --out results/first.html
```

`run.py` 不传 `--out` 仅跑内存库；默认生成 HTML 报告。示例仅演示机制，不代表有效策略。

## 功能入口

| 主题 | 文档 |
| --- | --- |
| 数据接入、对齐与失败模式 | [backend_guide.md](docs/backend_guide.md) |
| 因子定义、算子与研究方法 | [factor_library.md](docs/factor_library.md) · [factor_research.md](docs/factor_research.md) |
| 策略接口、模式、条件单与撮合 | [strategy_guide.md](docs/strategy_guide.md) · [strategy_patterns.md](docs/strategy_patterns.md) |
| ML 模型声明、训练与消费 | [ml_guide.md](docs/ml_guide.md) |
| CLI 命令、结果库、回放与归因 | [cli_and_research.md](docs/cli_and_research.md) · [results_analysis.md](docs/results_analysis.md) |
| 实盘 V2 账本与每日闭环 | [live_guide.md](docs/live_guide.md) |
| Agent 任务 Skill 路由 | [docs/index.md#skills](docs/index.md#skills) |

软件仅用于研究与历史回测；实盘账本不连接券商自动下单。
