# ML 模型：声明、训练与消费

[文档导航](index.md) · [因子机制](factor_library.md) · [因子研究](factor_research.md)

模型经策略 YAML `models` 节声明，引擎加载期校验并推理；**策略代码严禁自行加载 ONNX**（`scripts/check_anticorrupt.py` 强检）。scope 由特征自动推导：含账户态特征 → `holding`，否则 → `panel`。

| 维度 | `panel`（无账户态） | `holding`（含账户态） |
| --- | --- | --- |
| 特征 | 因子 + backend raw 列 | 行情列 + 账户态（`hold_days` / `ret_from_entry`） |
| 求值时机 | preload（因子物化后、`factor_universe` 裁切前） | 每日决策点（`select`/`calc_conditions` 前）逐持仓 |
| 分数通道 | 面板列 `ml_<name>`（可进 `factor_specs`） | 注入持仓 bar dict `ml_<name>`（供 `conditions.model_exit` 或钩子读） |

推理仅惰性依赖 `onnxruntime`；训练额外需 `xgboost` + `onnxmltools` + `scikit-learn`。

<a id="configuration"></a>
## 配置与 Meta 契约

### `models` 节（策略 YAML）

`{模型名: {artifact, meta?, features?}}`（`role` 已废弃仅告警忽略）：
- `artifact`（必填）：ONNX 路径（相对策略 YAML 或绝对）；加载期按 meta 的 `artifact_sha256` 校验字节哈希。
- `meta`（可选）：默认同目录同名 `.meta.json`。
- `features`：`{factors: [...], raw: [...], state: [...]}`；首训引导必填，meta 存在时以 meta 为准（YAML 内联 `factors`/`raw` 须与 meta 一致或省略）。

**账户态特征（训练重放与引擎推理共用公式）**：
- `hold_days`：持仓交易日数（成交当日决策点为 1，逐交易日 +1）。
- `ret_from_entry`：当日裸收盘 / 买入均价 − 1（裸价口径；加仓日重算 `cost/shares`，现金分红除息日按 `pre_close / (pre_close + 每股税前红利)` 缩放 `entry_price`）。

### `model_meta.json`（v3，训练自动导出，勿手写）

强制 `META_VERSION == 3`（v2 被拒绝）。核心键：`version`、`name`、`scope`、`features`（`{factors, raw}`）、`state_features`（输入向量列序固定 `factors + raw + state_features`）、`post_transform`（`none`/`xs_rank`/`xs_zscore`，作用于输出分数）、`label`、`train_window`、`metrics`、`n_train`/`n_test`、`scaler_mean`/`scaler_std`（维度不符加载报错）、`artifact_sha256`、`n_trees`、`best_iteration`。

### 引擎推理行为

- 缺失特征与 `±inf` 在 scaler 后填 0（中性）；缺失过半则无分数（panel 该行 NaN、holding 不注入键、`model_exit` 不触发）。
- 回测窗口与 `train_window` 重叠时告警（不阻断，支持 walk-forward）。
- `config.ml_log: "full"` 落盘全截面到 `ml_predictions`，缺省仅落盘决策相关标的。

<a id="training-cli"></a>
## `scripts/ml_train.py` 与训练纪律

```bash
# panel：标签 = horizon 日前向收益（hfq）截面 pct rank
uv run python scripts/ml_train.py strategies/my_strategy/config.yaml \
  --model alpha_xs --start 20220101 --end 20250630 --horizon 5 [--post-transform xs_rank]

# holding：标签 = 结果库 trade_log 中 TREND_BREAK 净亏损回合
uv run python scripts/ml_train.py strategies/my_strategy/config.yaml \
  --model tb_guard --start 20220101 --end 20250630 --db results/baseline.duckdb [--run-id 1] --lookahead 3
```

<a id="training"></a>
- **同源与训练域**：特征面板调用引擎同一物化函数；训练域取 `filter_rules.index_universe` 并集并按 PIT 过滤（未配置或无快照告警回退全市场），自动前伸 warmup。holding 缺省取 `--db` 最新 `completed` run。
- **切分与导出**：按交易日 80/20 切分，切点前剔除 `horizon`/`lookahead` 个交易日（embargo）；scaler 仅在训练段拟合，early stopping 用训练段尾 15%；样本下限 panel ≥ 500 行、holding ≥ 100 行且正样本 ≥ 20。导出前校验原模型与 ONNX 最大误差 ≤ `1e-4`，双文件分别 `os.replace`（加载期 `artifact_sha256` 防半写不一致）。
- **指标差异注意**：训练侧 `btcore.ml.metrics.summarize_ic` 键名为 `ic_pos_ratio`、`layered_returns` 为各层平均前向收益（默认 10 层）；`research.factor_eval` 为 `ic_positive_ratio` 与累计收益曲线（默认 5 档），跨工具对比勿混用。

<a id="bootstrap"></a>
## 首次训练与消费

```yaml
models:
  alpha_xs: {artifact: ml_model/alpha_xs.onnx, features: {factors: [mom20], raw: [turnover_rate]}}
  tb_guard: {artifact: ml_model/tb_guard.onnx, features: {factors: [mom20], state: [hold_days, ret_from_entry]}}
factor_specs: [{factor: ml_alpha_xs, weight: 1.0}]
conditions: {model_exit: [{model: tb_guard, threshold: 0.6}]}
```

首训允许 artifact 缺失但须内联 `features`；回测加载时 artifact 与 meta v3 均须存在。holding 分数不可进 `factor_specs`；`ML_EXIT` 在 T 日生成、T+1 开盘按条件单护栏撮合，未成交不自动顺延。

<a id="evaluation"></a>
## 样本外评估与版本

- 内部 80/20 切分不替代独立样本外验证：panel 用 `scripts/factor_eval.py --model` 复测样本外 IC/衰减，holding 查覆盖率/误报/漏报与换手磨损。
- `post_transform` 改变分数分布（`panel` 按物化域、`holding` 按当日持仓截面；分类概率经 `xs_rank` 后不再是概率），`model_exit` 阈值须按新语义调整。
- 滚动重训保留各窗 artifact/meta 不覆盖历史；`sweep.py` 扫模型须用绝对路径。

<a id="observability"></a>
## 观测、排错与已知边界

- 追溯位置：`runs.config_json.models_meta` 与 `_run_manifest`（后者含完整模型契约与生效因子闭包；完整因子库文件不落盘）、`ml_predictions`、`debug_snapshots.bars_subset`（含 panel 与 holding 注入的 `ml_*`）。
- 常见排错：artifact/meta 缺失或 `features` 不一致 → 按契约重训（勿手写 meta）；不触发 → 查特征缺失过半、分数覆盖、阈值、scope 与撮合拒单。
- **已知边界**：
  1. meta 存在时 YAML 内联 `state` 不参与一致性校验，scope 恒由 meta 的 `state_features` 决定；改 scope 须重训。
  2. `post_transform` 仅由训练参数写入 meta，在 YAML `models` 条目写同名键静默无效。
  3. panel 标签 `xs_forward_return` 按个股组内 `shift(-horizon)` 行位移，停牌缺行时跨度可能多于 `horizon` 个市场交易日。
