# 开发指南与目录归属

[文档导航](index.md) · [AGENTS](../AGENTS.md) · [架构](../ARCHITECTURE.md) · [审查协议](review_protocol.md)

## 检查与测试命令

```bash
uv sync --extra dev
uv run pytest tests/ -q
uv run ruff check btcore/ tests/ scripts/ research/ strategies/ factors/ adapters/
uv run python scripts/check_anticorrupt.py
uv run python scripts/check_skill_sync.py
# 门禁：查未决 P0/P1 + 反腐 + skill 同步 + 全量 pytest（Ruff 另跑）
uv run python scripts/review_gate.py done --full
```

- 测试使用仓库 parquet fixtures，无需本机行情库；ML 可选依赖决定相关测试是否跳过。
- `scripts/dump_fixtures.py` 会用真实库覆盖 fixtures，仅在明确需要时运行。
- 计算修复先写独立期望的失败回归再最小修改；涉及资金/撮合/公司行为/统计/时序时核验对应不变量，因果改动加未来扰动/截断检验。

<a id="layout"></a>
## 目录归属与资产保护

| 路径 | 用途 | 维护约束 |
| --- | --- | --- |
| `btcore/` | 引擎、数据接口、因子/撮合/ML/database | 遵守 `scripts/check_anticorrupt.py` 单向依赖 |
| `adapters/` | 后端实现与可分发模板 | 本机配置与 `.template` 分开维护，勿覆盖 |
| `factors/` | 用户因子库与模板 | YAML 是用户数据，不按生成物清理 |
| `strategies/examples/` | 教学策略 | 与文档命令保持一致 |
| `strategies/{selected,exploring,archive}/` | 本机精选/研究/归档策略 | 迁移前核对相对路径与模型引用 |
| `research/` | 可导入研究与实盘工具库 | 不放 CLI 或一次性结果 |
| `scripts/` | CLI、检查、基准与 `diagnostics/` 复现脚本 | 保持命令路径稳定 |
| `tests/` | 单元、集成、回归与 `test_invariants/` | review 回归是长期测试 |
| `results/`、`live/`、`logs/`、`archive/` | 本机结果库/研究状态、实盘账本、日志 | **非缓存**；不因 `.gitignore` 或相似内容批量删除，核验用副本 |
| `docs/devlog/` | 本机私有研究笔记 | 不随仓库分发；不将私有结论搬进公开文档 |
| `docs/reviews/YYYY-MM-DD/` | 历史审查、归档方案与证据 | 归档事实，不随文档整理改写历史结论 |

可再生缓存仅限 `__pycache__/`、`*.pyc`、`.pytest_cache/`、`.ruff_cache/`、`.coverage*`、`htmlcov/`、`coverage.xml`；不清理 `.venv/` 与 `.git/`。

## 单一事实源与同步检查

| 内容 | 唯一维护位置 |
| --- | --- |
| 项目定位、首次运行 | `README.md` |
| 全局约束、按需路由、文档治理理念 | `AGENTS.md` |
| 分层、生命周期、跨模块不变式 | `ARCHITECTURE.md` |
| 导航与 skill 路由 | `docs/index.md` |
| 接口/参数/算子/数据/ML/实盘语义 | 对应 `docs/*_guide.md`、`factor_library.md`、`cli_and_research.md`、`results_analysis.md` |
| 研究方法与策略模式 | `docs/factor_research.md`、`docs/strategy_patterns.md` |
| 任务触发、步骤、停止条件 | `.agents/skills/*/SKILL.md` |
| 审查规则与核查矩阵 / 发现台账 | `docs/review_protocol.md` / `docs/review_backlog.yaml` |

- `scripts/check_skill_sync.py` 机械对账：skill 清单与 frontmatter、文档/skill 中 `scripts/` 行的 CLI 选项、因子算子表与布尔 `* 1`、策略 `select`/过滤/条件单/引擎默认参数、ML `META_VERSION` 与账户态特征、全部本地 Markdown 链接与锚点。
- 不得为通过检查删除事实覆盖；修改检查脚本时同步运行 `pytest tests/test_skill_sync.py`。
