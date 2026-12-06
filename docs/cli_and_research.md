# CLI 命令参考

[文档导航](index.md) · [结果分析](results_analysis.md) · [开发指南](development.md)

从仓库根目录运行（可加 `uv run`），日期均为 `YYYYMMDD`；完整参数以 `python scripts/<脚本>.py --help` 为准。后端默认 `adapters.tushare:TushareBackend`，由 `DDUP_BACKEND=module:Class` 切换。
另见：[ML 训练 CLI](ml_guide.md#training-cli) · [实盘 V2 CLI](live_guide.md#workflow) · [门禁命令](development.md)。

按需阅读：[run](#run) · [factor_eval](#factor-eval) · [report](#report) · [compare](#compare) · [cross_validate](#cross-validate) · [sweep](#sweep) · [replay](#replay) · [dump_brinson_data](#brinson-export)

<a id="run"></a>
## `run.py` — 运行回测

```bash
python scripts/run.py <策略YAML> --start YYYYMMDD --end YYYYMMDD \
  [--capital N] [--out results/run.duckdb] [--report report.html | auto] [--no-report]
```

- 缺省 `--out` 跑内存库不落盘；`--report` 缺省 `auto` 写到 `<策略目录>/reports/<yaml名>_<起>_<止>.html`。
- 同库写入须串行，并行任务分库且写期间勿持有跨进程读连接。

<a id="factor-eval"></a>
## `factor_eval.py` — 因子与 panel 模型评估

```bash
python scripts/factor_eval.py <因子逗号列表> --start YYYYMMDD --end YYYYMMDD \
  [--factor-library path] [--model path.onnx] [--universe CSI300] \
  [--forward 5 | --decay 1,3,5,10,20] [--exec-price close|next-open] \
  [--n-quantiles 5] [--benchmark 000300.SH]
```

- 与引擎同源前伸 warmup；`--model` 仅支持 panel scope（使用 `--model` 时可省略位置参数）。
- `--universe` 支持 `CSI300`/`CSI500`/`CSI1000` 或指数代码（区间并集加载 + PIT 过滤）；引用 `idx_ret` 须传 `--benchmark`。
- `--decay` 与非默认 `--forward` 互斥；坍缩因子走 `compute_breadth` 口径并跳过截面评估（取日频序列请调 Python `compute_breadth`），不支持普通因子嵌套引用坍缩节点。

<a id="report"></a>
## `report.py` — 单 run HTML 报告

```bash
python scripts/report.py <结果库.duckdb> [--run-id N] --out report.html
```

只读加载生成零依赖内联 SVG HTML；缺 `--run-id` 取最新 run。老 run 缺 `stats_json` 时在内存重算不改库。

<a id="compare"></a>
## `compare.py` — 多 run 对比

```bash
python scripts/compare.py <结果库.duckdb> [--runs 1,2,3] [--html compare.html]
```

打印对比指标表并可选输出归一化净值叠加 HTML；不足 2 个 run 退出码 1。

<a id="cross-validate"></a>
## `cross_validate.py` — 回测交叉验证

```bash
python scripts/cross_validate.py <结果库.duckdb> [--run-id N] [--strategy name] [--capital N]
```

**退出码 = 发现问题数**（0 = 通过）。检查项与阈值见 [results_analysis.md](results_analysis.md#cross-validation)。

<a id="sweep"></a>
## `sweep.py` — 参数扫描

```bash
python scripts/sweep.py <sweep_config.yaml> --start YYYYMMDD --end YYYYMMDD \
  [--out results/sweep.duckdb] [--capital N] [--dry-run]
```

配置格式：`base: <基础YAML>`（相对工作目录）+ `params: {"config.top_k": [3, 5], "factor_specs.0.weight": [0.5, 1.0]}`（点分路径，候选须为列表，取笛卡尔积；先 `--dry-run` 核对）。
- 串行子进程调用 `run.py --no-report`，同时写标准 `runs` 表与 `sweep_results` 表；单组合失败跳过并留 stderr，全失败非零退出。
- 临时 YAML 会转换 `factor_library` 为绝对路径，但 `models` 的 `artifact`/`meta` 未自动转换，扫模型请用绝对路径。展开工具：`research.sweep.expand_params`。

<a id="replay"></a>
## `replay.py` — 决策回放

```bash
python scripts/replay.py <结果库.duckdb> [--run-id N] [--symbol SYM] [--date YYYYMMDD] [--list-symbols]
```

消费 `Engine(..., debug=True)` 写入的 `debug_snapshots`；无匹配快照 stderr 报错并退出码 1。

<a id="brinson-export"></a>
## `dump_brinson_data.py` — Brinson 离线数据导出

```bash
python scripts/dump_brinson_data.py <行情库.duckdb> [--out brinson_data] \
  [--index 000300.SH] [--start YYYYMMDD --end YYYYMMDD] [--result-db results/run.duckdb]
```

导出 `industry_map.parquet`、`sw_returns.parquet`、`benchmark_weights.parquet`；同时提供 `--result-db` 与 `--start`/`--end` 时自动导出 `bars.parquet`（缺日期组合先报错再写文件）。消费见 [results_analysis.md](results_analysis.md#attribution)。
