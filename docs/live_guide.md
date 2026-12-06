# 实盘 V2 指南：账户、会话与执行计划

[文档导航](index.md) · [架构](../ARCHITECTURE.md#ml-live-design) · [V2 验收契约归档](reviews/2026-10-24/live_redesign.md)

实盘 V2 是本地单账户 A 股日频**手动执行工作台**：券商快照为账户事实（`research/live_account.py`），策略会话从启用边界确定性重放产出只读预览（`research/live_strategy.py`），接受后由计划层管理预算/依赖/订单状态机（`research/live_plan.py`），门面与 CLI 在 `research/live.py` / `scripts/live.py`。不连接券商、不自动下单。

<a id="workflow"></a>
## 每日闭环

```text
券商对账单 → import（事实+快照）
  ├─ clean → 自动确认（status 立即可见）
  └─ 有差异 → 候选：补 cashflow/adjust-shares 后 confirm，或 --takeover 接管（转收益缺口）
preview（只读）→ 人工核对 → accept（落库+预留预算）
人工执行 → submit / fill / reject / cancel-order / unknown→resolve
次日 import 新对账单 → 循环（过期计划 expire 释放预留）
```

```bash
python scripts/live.py init live/main.duckdb --account-id main
python scripts/live.py import live/main.duckdb statement.yaml
python scripts/live.py status live/main.duckdb [--with-session] [--json]
python scripts/live.py activate live/main.duckdb --date 20260803 \
  --yaml strategies/selected/xxx/config.yaml --anchors anchors.yaml
python scripts/live.py preview live/main.duckdb [--date D] [--json]
python scripts/live.py accept live/main.duckdb [--date D]
python scripts/live.py submit live/main.duckdb --order <id>
python scripts/live.py fill live/main.duckdb --order <id> --date D --qty N --price P [--commission C] [--tax T]
python scripts/live.py orders live/main.duckdb --plan <plan_id>
```

写命令成功输出 JSON（`ok:true`），`status`/`preview` 默认输出表格（加 `--json` 输出 JSON）；错误输出 `{ok:false, code, message}`（退出码 1 = 业务/校验/状态错误，2 = 参数/文件错误；稳定 `code`：`validation`/`conflict`/`state`/`schema`/`not_found`/`unsupported`）。`preview` 与 `status` 不推进会话状态（默认 `status` 为只读连接）。

<a id="input"></a>
## 对账单与成交输入

`statement.yaml`（`import`）：

```yaml
date: "20260803"            # 非开市日先归一到最近开市日
cash: 41233.55              # 或 cash_balance + cash_available
holdings:                   # 必填全量持仓（空仓传 []）
  - {symbol: 600519.SH, shares: 100, available: 100}
fills:                      # 可选；幂等按 (source, trade_id)
  - {symbol: 000001.SZ, side: SELL, quantity: 1000, price: 12.34, trade_id: "20260803-001", fee_commission: 2.47, fee_tax: 6.17}
cash_flows:                 # deposit / withdrawal / fee / dividend / tax / explicit_adjustment
  - {category: deposit, amount: 5000.0}
share_adjustments:          # corporate_action / manual
  - {symbol: 600519.SH, delta_shares: 100, category: corporate_action, reason: "10送1"}
```

- **账户事实契约**：首份对账单即开仓基准（允许中途建账，历史不全只标 `PnL incomplete` 不阻交易）；后续先入事实再导快照，差异存候选不偷换正式状态；无自动 ADJUST，入金不冒充收益；不同 `trade_id` 的同价同量成交都保留，同 ID 异内容拒绝；更正用修正事件不改历史；持仓政策支持 `managed`（须显式入场锚点，不编造）/ `exit_only` / `observe`（仍计资产与资金占用）。
- **规范 CSV 导入（`import-fills`）**：表头 `trade_id,date,symbol,side,quantity,price,fee_commission,fee_tax,fee_transfer,fee_other,note`（`trade_id` 缺省按 `{batch_id}#r{行}`，行缺 `date` 用 `--date`）。

<a id="operations"></a>
## 预览、计划与执行

- **会话与预览**：`activate` 固定策略版本（换策略须新 activation）；`preview` 只读可重复，不推进状态（`--trial-yaml` 试算不改正式会话）；重启恢复从启用边界确定性重放，不 pickle 对象。
- **接受与预算**：`accept` 幂等，快照/策略变化后旧预览不可接受；`skip --reason` 记跳过审计。等权口径与回测一致，同批支出+费用不超过可用现金减预留；卖出回款仅为买单依赖条件，未成交不解锁、部分回款按比例释放（`orders` 附 `gate` 判定）。
- **条件单与状态机**：`STOP_LOSS`/`TAKE_PROFIT`/`TRAILING_TP` 转为互斥组保护单，已触发 `ML_EXIT` 转明确卖单，不支持类型显式 `UnsupportedConditionError`。状态机：`planned → submitted → partial/filled/cancelled/rejected`；提交超时置 `unknown` 须 `resolve` 核验，禁止盲目重发（稳定 `client_order_id = {plan_id}#{seq}`）。`fill` 默认 ID 为 `{order}#{date}#{qty}@{price}`，同单同日同价同量多笔真实成交须显式 `--trade-id` 区分。成交回报与账本事实同一原子事务，任一步失败整体回滚。

<a id="troubleshooting"></a>
## 排错速查

| 现象 | 处理 |
| --- | --- |
| `code: validation` / `conflict` / `state` | 按 message 修正输入、区分幂等冲突或核对状态机前置条件 |
| `stored_candidate` | 查看 `pending_diffs`，补 `cashflow`/`adjust-shares` 后 `confirm`，或 `--takeover` |
| `blocked_reason`（预算） | 存在待确认差异或负可用现金；先对账/接管（不阻断卖出） |
| `PnL incomplete` / 预览版本拒绝 | 接管缺口或缺收盘价属收益口径说明；策略改动须新 `activate` |

旧 V1 账本（`ledger_meta`）会被只读识别并明确拒绝，不写坏文件。

<a id="verification"></a>
## 离线演练与回归

```bash
uv run pytest tests/test_live_account.py tests/test_live_plan.py tests/test_live_strategy.py tests/test_live.py -q
uv run python scripts/live_e2e_check.py   # 用 fixtures 在临时目录跑全闭环，不碰真实账本
```

离线演练不替代真实券商对账；无真实券商快照时须如实报告“未验证”。
