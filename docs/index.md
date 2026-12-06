# ddup 文档导航

从当前任务进入，只读所需主题。接口契约以专题指南为准，操作流程由 skill 提供，历史记录仅代表当时版本与样本。

## 按任务阅读

| 任务 | 起点 | 深入 |
| --- | --- | --- |
| 首次运行 | [README](../README.md) | [回测 CLI](cli_and_research.md#run) |
| 系统架构与跨模块契约 | [ARCHITECTURE](../ARCHITECTURE.md) | [生命周期](../ARCHITECTURE.md#lifecycle) · [契约](../ARCHITECTURE.md#contracts) |
| 接入行情、财报、行业与指数 | [后端指南](backend_guide.md) | [数据对齐](backend_guide.md#alignment) · [能力缺失](backend_guide.md#failure-modes) |
| 写因子、查算子、理解物化域 | [因子机制](factor_library.md) | [算子表](factor_library.md#operators) · [物化与 CSE](factor_library.md#materialization) |
| 评估因子、多因子合成、实验方法 | [因子研究](factor_research.md) | [评估 CLI](cli_and_research.md#factor-eval) · [实验](factor_research.md#experiments) |
| 设计策略、配仓、条件单与撮合 | [五要素与模式](strategy_patterns.md) | [策略接口与执行](strategy_guide.md) |
| 训练与消费 ML 模型 | [ML 指南](ml_guide.md) | [配置](ml_guide.md#configuration) · [训练](ml_guide.md#training) · [排错](ml_guide.md#observability) |
| 运行回测、扫描、报告、回放 | [CLI 参考](cli_and_research.md) | [结果分析](results_analysis.md) |
| 解释收益、费用、交叉验证与归因 | [结果分析](results_analysis.md) | [事件与统计](results_analysis.md#events) · [Brinson](results_analysis.md#attribution) |
| 实盘 V2 建账、对账、预览与执行 | [实盘指南](live_guide.md) | [每日闭环](live_guide.md#workflow) · [排错](live_guide.md#troubleshooting) |
| 修改代码、目录归属与文档维护 | [开发指南](development.md) | [AGENTS](../AGENTS.md) · [目录归属](development.md#layout) |
| 有边界审查、核查矩阵与 backlog | [审查协议](review_protocol.md) | [核查矩阵](review_protocol.md#checklist) · [backlog](review_backlog.yaml) · [历史索引](reviews/README.md) |

<a id="skills"></a>
## Agent 任务入口（Skills）

| skill | 适用任务 |
| --- | --- |
| [ddup-research-loop](../.agents/skills/ddup-research-loop/SKILL.md) | 多轮研究、恢复研究状态、决定下一轮或收官 |
| [ddup-factor-research](../.agents/skills/ddup-factor-research/SKILL.md) | 因子设计、IC/分层/衰减、多因子合成与广度 |
| [ddup-strategy-craft](../.agents/skills/ddup-strategy-craft/SKILL.md) | 编写/修改策略、配仓与条件单 |
| [ddup-experiment-design](../.agents/skills/ddup-experiment-design/SKILL.md) | 对照实验、参数扫描、样本外验证 |
| [ddup-backtest-analysis](../.agents/skills/ddup-backtest-analysis/SKILL.md) | 解释回测、独立核算、定位异常交易 |
| [ddup-ml-research](../.agents/skills/ddup-ml-research/SKILL.md) | ML 模型训练、评估与策略消费 |
| [ddup-live-ops](../.agents/skills/ddup-live-ops/SKILL.md) | 已授权的实盘 V2 账本操作与排错 |
| [ddup-review-gate](../.agents/skills/ddup-review-gate/SKILL.md) | 代码审查、发现登记与修复验收 |
