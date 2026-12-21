"""实盘 V2 CLI — 账户事实 / 策略会话 / 执行计划（docs/live_guide.md）。"""

import argparse
import datetime
import json
import sys
from contextlib import contextmanager

from btcore.provider import DataProvider
from research import cli_common
from research import live as _lv
from research.live_account import AccountLedger, LiveAccountError
from research.live_plan import PlanStore, gate_order
from research.live_strategy import StrategySession

_OPEN = ("planned", "submitted", "partial", "unknown")

def _print_json(obj) -> None: print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))
def _error(code: str, message: str, **extra) -> None:
    _print_json({"ok": False, "code": code, "message": message, **extra})
def _ok(**payload) -> int:
    _print_json({"ok": True, **payload})
    return 0

def _make_provider(fixtures_dir: str | None = None) -> DataProvider:
    if fixtures_dir:
        from tests.conftest import MockDataBackend
        backend = MockDataBackend(fixtures_dir)
        provider = DataProvider(backend)
        provider._live_cli_closer = getattr(backend, "close", None)
        return provider
    return cli_common.make_provider()

@contextmanager
def _session_ctx(db: str, fixtures_dir: str | None = None, *, strategy=None):
    provider, ledger = _make_provider(fixtures_dir), AccountLedger.open(db)
    try:
        yield StrategySession.open(ledger, provider, strategy=strategy)
    finally:
        closer = getattr(provider, "_live_cli_closer", None) or getattr(
            provider.backend, "close", None)
        if callable(closer):
            closer()
        ledger.close()

def _store_only(db: str, fn) -> int:
    with AccountLedger.open(db) as ledger:
        return _ok(**fn(PlanStore.attach(ledger)))
def _load_yaml_strategy(yaml_path: str):
    from btcore.strategy_loader import load_strategy
    return load_strategy(yaml_path)
def _today() -> str: return datetime.datetime.now().strftime("%Y%m%d")
def _order_out(o, *fields) -> dict:
    return {k: getattr(o, k) for k in ("client_order_id", "status", *fields)}

def cmd_init(args) -> int:
    with AccountLedger.create(args.db, account_id=args.account_id,
                              broker=args.broker, note=args.note) as ledger:
        return _ok(db=args.db, account_id=ledger.account_id,
                   schema_version=ledger.status().schema_version)

def cmd_import(args) -> int:
    with AccountLedger.open(args.db) as ledger:
        res = _lv.import_statement(ledger, _lv._load_yaml_map(args.file), source=args.source)
    snap, extra = res["snapshot"], {}
    if res["fills"] is not None:
        extra["fills"] = {"appended": res["fills"].appended, "skipped": res["fills"].skipped}
    if snap.action == "stored_candidate" and snap.diff is not None:
        extra.update(pending_diffs=_lv._diff_dict(snap.diff),
                     next="补录解释差异的事实（cashflow/adjust-shares）后 confirm；或 --takeover")
    return _ok(snapshot={"snapshot_id": snap.snapshot.snapshot_id, "as_of": snap.snapshot.as_of,
                         "action": snap.action}, cash_flows=len(res["cash_flows"]),
               share_adjustments=len(res["share_adjustments"]), **extra)

def cmd_import_fills(args) -> int:
    with AccountLedger.open(args.db) as ledger:
        r = _lv.import_fills_file(ledger, args.file, source=args.source,
                                  default_date=args.date, batch_id=args.batch_id)
    return _ok(appended=r.appended, skipped=r.skipped, action=r.action)

def cmd_confirm(args) -> int:
    with AccountLedger.open(args.db) as ledger:
        if args.takeover:
            if not args.reason:
                _error("validation", "接管必须提供 --reason（审计可追溯）")
                return 2
            snap = ledger.takeover_candidate(args.snapshot, reason=args.reason)
            return _ok(action="takeover_confirmed", snapshot_id=snap.snapshot_id, as_of=snap.as_of)
        res = ledger.reconcile_candidate(args.snapshot)
    extra = ({"remaining_diffs": _lv._diff_dict(res.diff)}
             if res.diff is not None and not res.confirmed else {})
    return _ok(action=res.action, snapshot_id=res.snapshot.snapshot_id,
               confirmed=res.confirmed, **extra)

def cmd_cashflow(args) -> int:
    d = args.date or _today()
    with AccountLedger.open(args.db) as ledger:
        f = ledger.record_cash_flow(
            date=d, category=args.category, amount=args.amount, symbol=args.symbol or "",
            source=args.source, note=args.note,
            event_id=args.event_id or f"cli:{args.category}:{d}:{args.amount}")
    return _ok(flow_id=f.flow_id, date=f.date, category=f.category, amount=f.amount)

def cmd_adjust_shares(args) -> int:
    d = args.date or _today()
    with AccountLedger.open(args.db) as ledger:
        r = ledger.record_share_adjustment(
            date=d, symbol=args.symbol, delta_shares=args.delta, category=args.category,
            reason=args.reason, source=args.source,
            event_id=args.event_id or f"cli:{args.category}:{args.symbol}:{d}:{args.delta}")
    return _ok(adjustment_id=r.adjustment_id, date=r.date,
               symbol=r.symbol, delta_shares=r.delta_shares)

def cmd_policy(args) -> int:
    with AccountLedger.open(args.db) as ledger:
        if args.clear:
            ledger.set_holding_policy(args.symbol, "observe", reason=args.reason or "clear policy")
        else:
            kw: dict = {"reason": args.reason or ""}
            if args.policy == "managed":
                if not (args.anchor_date and args.anchor_price):
                    _error("validation", "managed 政策需要 --anchor-date 与 --anchor-price")
                    return 2
                kw.update(anchor_date=args.anchor_date, anchor_price=args.anchor_price)
            if args.expire_date:
                kw["expire_date"] = args.expire_date
            ledger.set_holding_policy(args.symbol, args.policy, **kw)
        dec = ledger.holding_policy(args.symbol)
        return _ok(symbol=args.symbol, policy=ledger.effective_policy(args.symbol),
                   declared=dec.policy if dec else None)

def cmd_activate(args) -> int:
    with _session_ctx(args.db, args.fixtures_dir,
                      strategy=_load_yaml_strategy(args.yaml)) as sess:
        anchors = _lv._load_yaml_map(args.anchors).get("anchors") if args.anchors else None
        rec = sess.activate(effective_date=args.date, yaml_path=args.yaml, anchors=anchors,
                            manage_anchored=not args.no_manage, note=args.note)
    return _ok(activation_id=rec.activation_id, effective_date=rec.effective_date,
               strategy=rec.identity.name, config_hash=rec.identity.config_hash[:12],
               code_hash=rec.identity.code_hash[:12], anchors=sorted(rec.anchors))

def cmd_preview(args) -> int:
    with _session_ctx(args.db, args.fixtures_dir) as sess:
        view = (sess.compute_trial(_load_yaml_strategy(args.trial_yaml), signal_date=args.date)
                if args.trial_yaml else sess.compute_preview(signal_date=args.date))
    payload = {**_lv.preview_payload(view), "ok": True}
    _print_json(payload) if args.json else print(_lv.render_preview_table(payload))
    return 0

def cmd_accept(args) -> int:
    with _session_ctx(args.db, args.fixtures_dir) as sess:
        plan = sess.accept(sess.compute_preview(signal_date=args.date), actor=args.actor)
    return _ok(plan_id=plan.plan_id, status=plan.status, signal_date=plan.signal_date,
               trade_date=plan.trade_date, reserved_total=round(plan.reserved_total, 2),
               orders=[{"client_order_id": o.client_order_id, "kind": o.kind, "symbol": o.symbol,
                        "planned_qty": o.planned_qty, "ref_price": o.ref_price,
                        "est_value": o.est_value, "budget_reserved": round(o.budget_reserved, 2),
                        "reason": o.reason} for o in plan.orders],
               instruction_sheet=_lv.ManualExecutor().instruction_sheet(plan))

def cmd_skip(args) -> int:
    with _session_ctx(args.db, args.fixtures_dir) as sess:
        p = sess.skip(sess.compute_preview(signal_date=args.date),
                      reason=args.reason, actor=args.actor)
    return _ok(plan_id=p.plan_id, status=p.status, skip_reason=p.skip_reason)

def cmd_fill(args) -> int:
    return _store_only(args.db, lambda s: _order_out(s.record_fill(
        args.order, date=args.date, quantity=args.qty, price=args.price,
        fee_commission=args.commission, fee_tax=args.tax, fee_transfer=args.transfer,
        fee_other=args.other, source=args.source, actor=args.actor, note=args.note,
        trade_id=args.trade_id or f"{args.order}#{args.date}#{args.qty}@{args.price}"),
        "filled_qty", "avg_fill_price", "budget_reserved"))

def cmd_resolve(args) -> int:
    fills = _lv._load_yaml_map(args.fills).get("fills") if args.fills else None
    return _store_only(args.db, lambda s: _order_out(s.resolve_unknown(
        args.order, args.status, fills=fills, reason=args.reason,
        actor=args.actor, source=args.source), "filled_qty"))

def cmd_orders(args) -> int:
    def run(store):
        items = []
        for o in store.orders(plan_id=args.plan):
            item = _lv._order_dict(o)
            if o.side == "BUY" and o.proceeds_alloc and o.status in _OPEN:
                g = gate_order(store, o.client_order_id)
                item["gate"] = {"allowed": g.allowed, "quantity": g.quantity, "reason": g.reason}
            items.append(item)
        return {"orders": items}
    return _store_only(args.db, run)

def cmd_status(args) -> int:
    if args.with_session:
        with _session_ctx(args.db, args.fixtures_dir) as sess:
            payload = {**_lv.status_payload(sess.ledger, sess), "ok": True}
    else:
        with AccountLedger.open(args.db, read_only=True) as ledger:
            payload = {**_lv.status_payload(ledger), "ok": True}
    _print_json(payload) if args.json else print(_lv.render_status_table(payload))
    return 0

def _order_action(method: str, extra_kw, extra_out):
    return lambda args: _store_only(args.db, lambda s: {
        **_order_out(o := getattr(s, method)(args.order, actor=args.actor, **extra_kw(args))),
        **extra_out(o)})

_REQ, _FLAG, _NONE, _EMPTY = ({"required": True}, {"action": "store_true"},
                              {"default": None}, {"default": ""})
_INT_R, _FLT_R, _FLT0 = ({"type": int, "required": True}, {"type": float, "required": True},
                         {"type": float, "default": 0.0})
_ACTOR = ("--actor", {"default": "user"})
_ORDER_BASE = (("--order", _REQ), _ACTOR)
_SESSION_BASE = (("--date", _NONE), ("--fixtures-dir", _NONE), _ACTOR)
_SRC_BRK, _SRC_USR = ("--source", {"default": "broker"}), ("--source", {"default": "user"})
_CLI_SPECS = (
    ("init", cmd_init, "建账本", ("db",), (
        ("--account-id", _REQ), ("--broker", _EMPTY), ("--note", _EMPTY))),
    ("import", cmd_import, "对账单导入", ("db", "file"), (_SRC_BRK,)),
    ("import-fills", cmd_import_fills, "成交导入", ("db", "file"), (
        _SRC_BRK, ("--date", _NONE), ("--batch-id", _NONE))),
    ("confirm", cmd_confirm, "确认候选快照", ("db",), (
        ("--snapshot", _INT_R), ("--takeover", _FLAG), ("--reason", _EMPTY))),
    ("cashflow", cmd_cashflow, "分类现金流", ("db",), (
        ("--category", {"required": True, "choices": [
            "deposit", "withdrawal", "fee", "dividend", "tax", "explicit_adjustment"]}),
        ("--amount", _FLT_R), ("--date", _NONE), ("--symbol", _EMPTY), _SRC_USR,
        ("--event-id", _EMPTY), ("--note", _EMPTY))),
    ("adjust-shares", cmd_adjust_shares, "股数调整", ("db",), (
        ("--symbol", _REQ), ("--delta", _INT_R),
        ("--category", {"default": "corporate_action", "choices": ["corporate_action", "manual"]}),
        ("--reason", _REQ), ("--date", _NONE), _SRC_USR, ("--event-id", _EMPTY))),
    ("policy", cmd_policy, "持仓管理政策", ("db",), (
        ("--symbol", _REQ), ("--policy", {"choices": ["managed", "exit_only", "observe"]}),
        ("--reason", _EMPTY), ("--anchor-date", _NONE),
        ("--anchor-price", {"type": float, "default": None}),
        ("--expire-date", _NONE), ("--clear", _FLAG))),
    ("activate", cmd_activate, "启用策略", ("db",), (
        *_SESSION_BASE, ("--yaml", _REQ), ("--anchors", {}),
        ("--no-manage", _FLAG), ("--note", _EMPTY))),
    ("preview", cmd_preview, "只读预览操作单", ("db",), (
        *_SESSION_BASE, ("--trial-yaml", _NONE), ("--json", _FLAG))),
    ("accept", cmd_accept, "接受预览落库", ("db",), _SESSION_BASE),
    ("skip", cmd_skip, "跳过决策", ("db",), (*_SESSION_BASE, ("--reason", _REQ))),
    ("submit", _order_action("record_submission", lambda a: {"note": a.note}, lambda o: {}),
     "已提交", ("db",), (*_ORDER_BASE, ("--note", _EMPTY))),
    ("fill", cmd_fill, "成交回报", ("db",), (
        *_ORDER_BASE, ("--date", _REQ), ("--qty", _INT_R), ("--price", _FLT_R),
        ("--commission", _FLT0), ("--tax", _FLT0), ("--transfer", _FLT0), ("--other", _FLT0),
        ("--trade-id", _NONE), _SRC_USR, ("--note", _EMPTY))),
    ("reject", _order_action("record_rejection", lambda a: {"reason": a.reason}, lambda o: {}),
     "拒单回报", ("db",), (*_ORDER_BASE, ("--reason", _REQ))),
    ("cancel-order", _order_action("record_cancellation", lambda a: {"reason": a.reason},
                                   lambda o: {"filled_qty": o.filled_qty}),
     "撤单回报", ("db",), (*_ORDER_BASE, ("--reason", _REQ))),
    ("unknown", _order_action(
        "mark_unknown", lambda a: {"note": a.note},
        lambda o: {"hint": "只能 resolve 查询核验后恢复，不能重发"}),
     "标记未知", ("db",), (*_ORDER_BASE, ("--note", _EMPTY))),
    ("resolve", cmd_resolve, "核验 unknown", ("db",), (
        *_ORDER_BASE, ("--status", {"required": True, "choices": [
            "submitted", "partial", "filled", "cancelled", "rejected"]}),
        ("--reason", _EMPTY), ("--fills", _NONE), ("--source", {"default": "query"}))),
    ("expire", lambda a: _store_only(a.db, lambda s: {
        "expired": [{"plan_id": p.plan_id, "status": p.status}
                    for p in s.expire_plans(a.as_of or _today(), actor=a.actor)]}),
     "过期计划", ("db",), (("--as-of", _NONE), _ACTOR)),
    ("cancel-plan", lambda a: _store_only(a.db, lambda s: {
        "plan_id": (p := s.cancel_plan(a.plan, reason=a.reason, actor=a.actor)).plan_id,
        "status": p.status}),
     "取消计划", ("db",), (("--plan", _REQ), ("--reason", _REQ), _ACTOR)),
    ("plans", lambda a: _store_only(a.db, lambda s: {
        "plans": [{"plan_id": p.plan_id, "status": p.status, "signal_date": p.signal_date,
                   "trade_date": p.trade_date, "reserved_total": p.reserved_total,
                   "skip_reason": p.skip_reason} for p in s.plans(status=a.status)]}),
     "计划列表", ("db",), (("--status", _NONE),)),
    ("orders", cmd_orders, "订单列表", ("db",), (("--plan", _NONE),)),
    ("status", cmd_status, "账户状态", ("db",), (
        ("--with-session", _FLAG), ("--fixtures-dir", _NONE), ("--json", _FLAG))),
)

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="实盘 V2：账户快照 / 对账 / 策略会话 / 执行计划")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, fn, help_text, positionals, opts in _CLI_SPECS:
        p = sub.add_parser(name, help=help_text)
        for pos in positionals:
            p.add_argument(pos)
        for flag, kwargs in opts:
            p.add_argument(flag, **kwargs)
        p.set_defaults(fn=fn)
    args = parser.parse_args(argv)
    try:
        return args.fn(args)
    except LiveAccountError as exc:
        _error(getattr(exc, "code", "live"), str(exc))
        return 1
    except (OSError, ValueError) as exc:
        _error("validation", str(exc))
        return 2

if __name__ == "__main__":
    sys.exit(main())
