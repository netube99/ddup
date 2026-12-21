"""实盘 V2 应用门面 — 组合账户、计划与会话层供 CLI/演练消费。"""

import csv
import json
from pathlib import Path

from research.live_account import (  # noqa: F401
    CASH_FLOW_CATEGORIES as _CASH_CATEGORIES,
)
from research.live_account import (
    POLICY_OBSERVE,
    AccountLedger,
    AccountValidationError,
    require_finite,
    require_whole_int,
)
from research.live_account import (
    SHARE_ADJ_CATEGORIES as _SHARE_CATEGORIES,
)
from research.live_plan import ManualExecutor, PlanStore, SimulatedExecutor  # noqa: F401
from research.live_strategy import StrategySession  # noqa: F401

_OPEN = ("planned", "submitted", "partial", "unknown")
_SHEET_KEYS = ("client_order_id", "action", "symbol", "quantity", "ref_price",
               "trigger_price", "est_value", "reason", "depends_on", "notes")

def _load_yaml_map(path: str) -> dict:
    import yaml
    if not Path(path).is_file():
        raise FileNotFoundError(f"文件不存在: {path}")
    payload = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(payload, dict):
        raise AccountValidationError(f"YAML 顶层必须是映射: {path}")
    return payload

def _norm_statement_holdings(holdings) -> list[dict]:
    if holdings is None:
        raise AccountValidationError("statement.holdings 必填（空仓传 []）")
    out = []
    for i, row in enumerate(holdings, start=1):
        if not isinstance(row, dict) or any(row.get(k) is None for k in ("symbol", "shares")):
            raise AccountValidationError(f"holdings 第 {i} 行非法或缺 symbol/shares: {row!r}")
        item = {"symbol": str(row["symbol"]),
                "shares": require_whole_int(row["shares"], f"holdings 第 {i} 行 shares", 1)}
        if row.get("available") is not None:
            item["available"] = require_whole_int(row["available"], "available", 0)
        if row.get("cost") is not None:
            item["cost"] = require_finite(row["cost"], "cost")
        out.append(item)
    return out

def import_statement(ledger: AccountLedger, statement: dict, *, source: str = "broker") -> dict:
    """对账单一站式导入：首份快照先立基准，后续先事实后快照（整体原子）。"""
    if not isinstance(statement, dict):
        raise AccountValidationError(f"statement 必须是映射: {type(statement).__name__}")
    if len(date := str(statement.get("date") or "")) != 8 or not date.isdigit():
        raise AccountValidationError(f"statement.date 需为 YYYYMMDD: {date!r}")
    import_id = str(statement.get("import_id") or f"{source}:{date}")
    flows_in, adj_in, fills_in = (statement.get(k) or [] for k in (
        "cash_flows", "share_adjustments", "fills"))
    for label, items in (("cash_flows", flows_in), ("share_adjustments", adj_in),
                         ("fills", fills_in)):
        if not isinstance(items, list):
            raise AccountValidationError(f"statement.{label} 必须是列表")
    cash, cbal, cavail = (statement.get(k) for k in ("cash", "cash_balance", "cash_available"))
    if cash is not None and (cbal is not None or cavail is not None):
        raise AccountValidationError("cash 与 cash_balance/cash_available 只能提供一组")
    if cash is not None:
        snap_kw = {"cash": require_finite(cash, "cash")}
    elif cbal is not None:
        snap_kw = {"cash_balance": require_finite(cbal, "cash_balance"),
                   **({"cash_available": require_finite(cavail, "cash_available")}
                      if cavail is not None else {})}
    else:
        raise AccountValidationError("statement 缺 cash（或 cash_balance）")
    norm_holdings = _norm_statement_holdings(statement.get("holdings"))

    def record_facts():
        def check_cat(label, idx, raw, allowed):
            if (cat := str(raw.get("category") or "")) not in allowed:
                raise AccountValidationError(f"{label} 第 {idx} 行 category 非法: {cat!r}")
            return cat

        flows = [ledger.record_cash_flow(
            date=str(r.get("date") or date),
            category=check_cat("cash_flows", i, r, _CASH_CATEGORIES),
            symbol=str(r.get("symbol") or ""),
            amount=require_finite(r.get("amount"), f"cash_flows 第 {i} 行 amount"),
            source=source, event_id=str(r.get("event_id") or f"{import_id}:cf{i}"),
            note=str(r.get("note") or "")) for i, r in enumerate(flows_in, start=1)]
        adjs = [ledger.record_share_adjustment(
            date=str(r.get("date") or date), symbol=str(r["symbol"]),
            category=check_cat("share_adjustments", i, r, _SHARE_CATEGORIES),
            delta_shares=require_whole_int(r["delta_shares"], "delta_shares"),
            reason=str(r.get("reason") or ""), source=source,
            event_id=str(r.get("event_id") or f"{import_id}:sa{i}"))
            for i, r in enumerate(adj_in, start=1)]
        fills = ledger.import_fills(source, import_id, fills_in, default_date=date,
                                    note="statement import") if fills_in else None
        return flows, adjs, fills

    def import_snap():
        return ledger.import_snapshot(
            as_of=date, source=source, import_id=import_id, holdings=norm_holdings,
            raw=json.dumps(statement, ensure_ascii=False, default=str), **snap_kw)

    with ledger.transaction():
        if ledger.confirmed_snapshot() is None:
            snapshot, (flows, adjs, fills_res) = import_snap(), record_facts()
        else:
            (flows, adjs, fills_res), snapshot = record_facts(), import_snap()
    return {"snapshot": snapshot, "fills": fills_res, "cash_flows": flows,
            "share_adjustments": adjs}

def import_fills_file(ledger: AccountLedger, path: str, *, source: str = "broker",
                      default_date: str | None = None, batch_id: str | None = None):
    """成交导入：规范 CSV 或 YAML/JSON {fills: [...]}。"""
    p = Path(path)
    if (suffix := p.suffix.lower()) in {".yaml", ".yml", ".json"}:
        rows = (_load_yaml_map(path) if suffix != ".json"
                else json.loads(p.read_text(encoding="utf-8"))).get("fills")
    elif suffix == ".csv":
        with open(path, encoding="utf-8", newline="") as handle:
            rows = []
            for i, raw in enumerate(csv.DictReader(handle), start=1):
                row = {k: v for k, v in raw.items() if k and v and str(v).strip()}
                if miss := [k for k in ("symbol", "side", "quantity", "price") if k not in row]:
                    raise AccountValidationError(f"CSV 第 {i} 行缺必需列 {miss[0]}: {raw!r}")
                rows.append(row)
    else:
        raise AccountValidationError(f"不支持的成交文件格式 {suffix!r}")
    if not isinstance(rows, list):
        raise AccountValidationError("成交文件需是 {fills: [...]} 或 CSV 表")
    if rows and any(not str(r.get("date") or "").strip() for r in rows) and not default_date:
        raise AccountValidationError("存在缺 date 的成交行且未提供 --date 缺省成交日")
    return ledger.import_fills(source, batch_id or p.name, rows,
                               default_date=default_date, note="fills file import")

def _snapshot_dict(s) -> dict:
    return {"snapshot_id": s.snapshot_id, "as_of": s.as_of, "source": s.source,
            "import_id": s.import_id, "status": s.status, "cash_balance": s.cash_balance,
            "cash_available": s.cash_available,
            "holdings": {k: h.shares for k, h in sorted(s.holdings.items())}}
def _diff_dict(diff) -> dict:
    if diff is None:
        return {}
    c = diff.cash
    return {"cash": ({"expected": round(c.expected, 2), "actual": round(c.actual, 2),
                      "delta": round(c.delta, 2)} if c is not None else None),
            "holdings": {s: {"expected": d.expected, "actual": d.actual, "delta": d.delta}
                         for s, d in sorted(diff.holding_diffs.items())}}
def _order_dict(o) -> dict:
    return {"client_order_id": o.client_order_id, "plan_id": o.plan_id, "kind": o.kind,
            "symbol": o.symbol, "side": o.side, "status": o.status, "planned_qty": o.planned_qty,
            "filled_qty": o.filled_qty, "ref_price": o.ref_price,
            "budget_reserved": round(o.budget_reserved, 2), "reason": o.reason,
            "depends_on": sorted(o.proceeds_alloc), "warnings": list(o.warnings)}

def status_payload(ledger: AccountLedger, session: StrategySession | None = None) -> dict:
    """status 命令载荷。"""
    st = ledger.status()
    payload: dict = {
        "account_id": ledger.account_id, "broker": ledger.broker,
        "history_incomplete": st.history_incomplete,
        "confirmed": _snapshot_dict(st.confirmed_snapshot) if st.confirmed_snapshot else None,
        "pending_candidates": [{"snapshot_id": c.snapshot_id, "as_of": c.as_of, "source": c.source,
                                "import_id": c.import_id, "diffs": _diff_dict(c.diff)}
                               for c in st.pending]}
    if (proj := st.projected) is not None:
        payload["projection"] = {
            "base_as_of": proj.base_as_of, "cash": round(proj.cash, 2),
            "cash_available": round(proj.cash_available, 2),
            "holdings": {s: h.shares for s, h in sorted(proj.holdings.items())}}
        payload["policies"] = ledger.effective_policies()
    if session is not None:
        if (act := session.active_activation()) is not None:
            payload["activation"] = {
                "activation_id": act.activation_id, "effective_date": act.effective_date,
                "strategy": act.identity.name, "config_hash": act.identity.config_hash[:12],
                "status": act.status}
        plans = session.plans
        payload.update(
            outstanding_reserved=round(plans.outstanding_reserved(), 2),
            open_orders=[_order_dict(o) for o in plans.orders() if o.status in _OPEN],
            active_plans=[{"plan_id": p.plan_id, "status": p.status, "signal_date": p.signal_date,
                           "trade_date": p.trade_date, "expiry_date": p.expiry_date}
                          for p in plans.plans(status="active") + plans.plans(status="partial")])
    return payload

def preview_payload(view) -> dict:
    """预览命令载荷。"""
    b = view.orders.budget
    return {
        "is_trial": view.is_trial, "activation_id": view.activation_id,
        "snapshot_id": view.snapshot_id, "signal_date": view.signal_date,
        "trade_date": view.trade_date, "expiry_date": view.expiry_date,
        "decision_hash": view.decision_hash, "replay_days": view.replay_days,
        "total_value": round(view.total_value, 2), "visible_holdings": dict(view.visible_holdings),
        "actions": view.actions, "orders": [o.canonical() | {"seq": o.seq}
                                            for o in view.orders.orders],
        "skipped": [dict(s) for s in view.orders.skipped], "warnings": list(view.warnings),
        "budget": {"cash_available": round(b.cash_available, 2),
                   "outstanding_reserved": round(b.outstanding_reserved, 2),
                   "blocked_reason": b.blocked_reason},
        "instruction_sheet": [{k: r[k] for k in _SHEET_KEYS}
                              for r in ManualExecutor().instruction_sheet_from(view.orders)]}

def render_status_table(p: dict) -> str:
    """人类可读 status 概览。"""
    if (c := p.get("confirmed")):
        h = c["holdings"]
        lines = [
            f"确认基准: snapshot {c['snapshot_id']} @ {c['as_of']}"
            f"（{c['source']}/{c['import_id']}）",
            f"现金: 余额 {c['cash_balance']:.2f} / 可用 {c['cash_available']:.2f}",
            "持仓: " + (", ".join(f"{s}×{n}" for s, n in h.items()) if h else "空仓")]
    else:
        lines = ["确认基准: 无（先导入并确认快照）"]
    if (pend := p.get("pending_candidates")):
        lines.append(f"待确认差异: {len(pend)} 笔候选"
                     f"（最新 {pend[-1]['snapshot_id']} @ {pend[-1]['as_of']}）")
    if (proj := p.get("projection")):
        lines.append(f"投影: 现金 {proj['cash']:.2f}（可用 {proj['cash_available']:.2f}），"
                     f"持仓 {len(proj['holdings'])} 只")
    if (obs := sorted(s for s, pol in (p.get("policies") or {}).items() if pol == POLICY_OBSERVE)):
        lines.append(f"observe（人工保留）: {', '.join(obs)}")
    if (a := p.get("activation")):
        lines.append(f"启用策略: {a['strategy']} @ {a['effective_date']}"
                     f"（activation {a['activation_id']}，{a['status']}）")
    if p.get("outstanding_reserved") is not None:
        lines.append(f"预算预留（在途订单）: {p['outstanding_reserved']:.2f}")
    if (oo := p.get("open_orders")):
        lines += ["在途订单:"] + [
            f"  {o['client_order_id']}  {o.get('action', o['kind'])} {o['symbol']}"
            f" {o['filled_qty']}/{o['planned_qty']} 股 [{o['status']}] {o['reason']}" for o in oo]
    return "\n".join(lines)

def render_preview_table(p: dict) -> str:
    """人类可读操作单。"""
    lines = [f"信号日 {p['signal_date']} → 执行日 {p['trade_date']}"
             f"（decision {p['decision_hash'][:12]}…，总资产 {p['total_value']:.2f}）"]
    if (reason := (p.get("budget") or {}).get("blocked_reason")):
        lines.append(f"预算阻止: {reason}")
    if (sheet := p.get("instruction_sheet")):
        lines.append("操作单:")
        for r in sheet:
            trig = f" 触发价 {r['trigger_price']:.2f}" if r.get("trigger_price") else ""
            dep = f"（依赖 {','.join(r['depends_on'])} 先成交）" if r.get("depends_on") else ""
            lines += [f"  {r['action']} {r['symbol']} {r['quantity']} 股 @参考 {r['ref_price']:.2f}"
                      f"{trig} ≈{r['est_value']:.0f} 元 [{r['reason']}]{dep}",
                      *(f"    - {n}" for n in r["notes"])]
    else:
        lines.append("操作单: 无订单（策略无动作或全部被跳过）")
    if (sk := p.get("skipped")):
        lines.append("跳过: " + "; ".join(f"{s['symbol']}（{s['reason']}）" for s in sk))
    return "\n".join(lines + [f"警告: {w}" for w in p.get("warnings") or ()])
