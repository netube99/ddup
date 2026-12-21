"""实盘 V2 计划与执行层 — docs/live_redesign.md §5。"""

import logging
import math
from dataclasses import dataclass, field

from btcore.costs import make_costs_fn
from research import live_account as _la

_acct = _la
_DV0, _DVS, _FEE_KEYS, _NN = _la._DV0, _la._DVS, _la._FEE_KEYS, _la._NN
POLICY_EXIT_ONLY, POLICY_MANAGED, POLICY_OBSERVE = (
    _la.POLICY_EXIT_ONLY, _la.POLICY_MANAGED, _la.POLICY_OBSERVE)
SIDE_BUY, SIDE_SELL = _la.SIDE_BUY, _la.SIDE_SELL
AccountLedger, LiveAccountError, _SqlMixin = _la.AccountLedger, _la.LiveAccountError, _la._SqlMixin
_dc, _ddl, _json, _now_utc, _r6, _sha1 = (
    _la._dc, _la._ddl, _la._json, _la._now_utc, _la._r6, _la._sha1)

logger = logging.getLogger(__name__)
PLAN_SCHEMA_VERSION, LOT_SIZE = 1, 100
KIND_BUY, KIND_SELL, KIND_ENTRY_COND, KIND_PROTECT = "BUY", "SELL", "ENTRY_COND", "PROTECT"
ORDER_PLANNED, ORDER_SUBMITTED, ORDER_PARTIAL = "planned", "submitted", "partial"
ORDER_FILLED, ORDER_CANCELLED, ORDER_REJECTED = "filled", "cancelled", "rejected"
ORDER_UNKNOWN, ORDER_EXPIRED = "unknown", "expired"
_ORDER_OPEN = frozenset({ORDER_PLANNED, ORDER_SUBMITTED, ORDER_PARTIAL, ORDER_UNKNOWN})
PLAN_ACTIVE, PLAN_SKIPPED, PLAN_EXPIRED = "active", "skipped", "expired"
PLAN_CANCELLED, PLAN_PARTIAL, PLAN_COMPLETED = "cancelled", "partial", "completed"
PLAN_SUPERSEDED = "superseded"
TRANSLATABLE_EXIT_CONDITIONS = frozenset({"STOP_LOSS", "TAKE_PROFIT", "TRAILING_TP", "ML_EXIT"})
TRANSLATABLE_ENTRY_CONDITIONS = frozenset({"LIMIT_BUY", "BREAKOUT_BUY"})

class PlanError(LiveAccountError):
    code = "plan"
class PlanValidationError(PlanError):
    code = "validation"
class PlanConflictError(PlanError):
    code = "conflict"
class PlanStateError(PlanError):
    code = "state"
class UnsupportedConditionError(PlanValidationError):
    code = "unsupported"

def _wrap(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except LiveAccountError as exc:
        raise PlanValidationError(str(exc)) from None

def validate_date_format(v, name: str = "date") -> str:
    return _wrap(_acct.validate_date_format, v, name)
def require_non_negative(v, name: str) -> float: return _wrap(_acct.require_non_negative, v, name)
def require_positive_price(v, name: str) -> float:
    return _wrap(_acct.require_positive_price, v, name)
def require_text(v, name: str) -> str: return _wrap(_acct.require_text, v, name)
def require_whole_int(v, name: str, minimum: int | None = None) -> int:
    return _wrap(_acct.require_whole_int, v, name, minimum=minimum)

@dataclass(frozen=True)
class ExecutionConfig:
    """执行计划容差与费用口径（缺省费率回退 btcore.constants）。"""
    max_positions: int = 20
    min_trade_amount: float = 0.0
    position_tolerance: float = 0.0
    price_deviation_limit: float | None = None
    cash_buffer: float = 0.0
    commission_rate: float | None = None
    min_commission: float | None = None
    stamp_tax_rate: float | None = None
    transfer_fee_rate: float | None = None

    def __post_init__(self):
        mp = self.max_positions
        if not isinstance(mp, int) or isinstance(mp, bool) or mp <= 0:
            raise PlanValidationError(f"max_positions 必须是正整数: {mp!r}")
        for name in ("min_trade_amount", "position_tolerance", "cash_buffer"):
            object.__setattr__(self, name, require_non_negative(getattr(self, name), name))
        if (lim := self.price_deviation_limit) is not None:
            object.__setattr__(self, "price_deviation_limit",
                               require_positive_price(lim, "price_deviation_limit"))
    def costs_fn(self):
        keys = ("commission_rate", "min_commission", "stamp_tax_rate", "transfer_fee_rate")
        return make_costs_fn({k: v for k in keys if (v := getattr(self, k)) is not None})

BudgetContext = _dc(
    "BudgetContext", cash_available=float, outstanding_reserved=float,
    blocked_reason=(str | None, None), _module=__name__,
    _ns={"spendable": property(lambda s: None if s.blocked_reason is not None
                               else max(0.0, s.cash_available - s.outstanding_reserved))})
HoldingView = _dc("HoldingView", symbol=str, shares=int, value=float,
                  policy=(str, POLICY_OBSERVE), avg_cost=(float | None, None), _module=__name__)
AccountView = _dc(
    "AccountView", snapshot_id=int, base_as_of=str, holdings=(dict, field(default_factory=dict)),
    ref_prices=(dict, field(default_factory=dict)), total_value=(float, 0.0),
    _module=__name__, _ns={"holding": lambda s, sym: s.holdings.get(sym)})
FillReport = _dc("FillReport", quantity=int, price=float,
                 **{k: (float, 0.0) for k in _FEE_KEYS}, _module=__name__)
PlannedOrder = _dc(
    "PlannedOrder", seq=int, kind=str, symbol=str, side=str, planned_qty=int, ref_price=float,
    est_value=float, est_fees=float, budget_reserved=(float, 0.0),
    proceeds_alloc=(dict, field(default_factory=dict)), reason=(str, ""),
    detail=(dict, field(default_factory=dict)), warnings=(list, field(default_factory=list)),
    _frozen=False, _module=__name__, _ns={"canonical": lambda s: {
        "kind": s.kind, "symbol": s.symbol, "side": s.side, "qty": s.planned_qty,
        "ref_price": _r6(s.ref_price), "est_value": _r6(s.est_value),
        "est_fees": _r6(s.est_fees), "budget_reserved": _r6(s.budget_reserved),
        "proceeds_alloc": {k: _r6(v) for k, v in s.proceeds_alloc.items()},
        "reason": s.reason, "detail": s.detail, "warnings": list(s.warnings)}})
PlanDraft = _dc(
    "PlanDraft", orders=tuple, skipped=tuple, warnings=tuple, budget=BudgetContext, mode=str,
    _module=__name__, _ns={"fingerprint": lambda s: _sha1(_json({
        "orders": [o.canonical() for o in s.orders], "skipped": [dict(x) for x in s.skipped],
        "warnings": list(s.warnings), "mode": s.mode}))})
PlanOrder = _dc(
    "PlanOrder", order_id=int, plan_id=str, client_order_id=str, seq=int, kind=str, symbol=str,
    side=str, reason=str, planned_qty=int, ref_price=float, est_value=float, est_fees=float,
    budget_reserved=float, proceeds_alloc=dict, detail=dict, warnings=tuple, status=str,
    filled_qty=int, avg_fill_price=float | None, filled_fees=float, created_at=str, updated_at=str,
    _module=__name__)
Plan = _dc(
    "Plan", plan_id=str, revision=int, activation_id=int, snapshot_id=int, signal_date=str,
    trade_date=str, expiry_date=str, status=str, decision_hash=str, decision_json=str,
    skip_reason=str, cash_available_at_accept=float, reserved_total=float, created_at=str,
    accepted_at=str, superseded_by=str, orders=(tuple, ()), _module=__name__,
    _ns={"open_orders": property(lambda s: tuple(o for o in s.orders if o.status in _ORDER_OPEN))})
ExecutionOutcome = _dc("ExecutionOutcome", client_order_id=str, status=str,
                       fills=(tuple, ()), reason=(str, ""), _module=__name__)
OrderGate = _dc("OrderGate", client_order_id=str, allowed=bool, quantity=int,
                reason=(str, ""), _module=__name__)

class _ProceedsPool:
    def __init__(self, sell_orders: list):
        self._available = {f"#{o.seq:02d}": o.est_value - o.est_fees for o in sell_orders}

    @property
    def total(self) -> float: return sum(self._available.values())
    def allocate(self, need: float) -> dict[str, float]:
        alloc, rem = {}, need
        for cid in sorted(self._available):
            if rem <= 1e-9:
                break
            if (take := min(rem, self._available[cid])) > 1e-9:
                alloc[cid], rem = take, rem - take
        return alloc
    def commit(self, alloc: dict) -> None:
        for cid, amt in alloc.items():
            self._available[cid] -= amt
    def release(self, alloc: dict) -> None:
        for cid, amt in alloc.items():
            self._available[cid] += amt

def _require_status(cur: str, allowed, msg: str) -> None:
    if cur not in allowed:
        raise PlanStateError(msg)
def _check_date_order(trd: str, sig: str) -> None:
    if trd < sig:
        raise PlanValidationError(f"trade_date {trd} 早于 signal_date {sig}")
def _lot_floor(amount: float, price: float) -> int:
    return int(amount / price / LOT_SIZE) * LOT_SIZE if price > 0 else 0
def _est_fees(costs_fn, side: str, turnover: float) -> float:
    return (sum(costs_fn(side, turnover)[k] for k in ("commission", "stamp_tax", "transfer_fee"))
            if turnover > 0 else 0.0)
def _valid_price(p) -> bool: return p is not None and math.isfinite(p) and p > 0

def build_plan(actions: dict, holding_conditions: dict, account: AccountView,
               budget: BudgetContext, config: ExecutionConfig) -> PlanDraft:
    """将 select() 动作与持仓条件转换为带预算/依赖/容差的订单草稿。"""
    if not isinstance(actions, dict) or not isinstance(holding_conditions, dict):
        raise PlanValidationError("actions 与 holding_conditions 必须是 dict")
    costs_fn = config.costs_fn()
    warnings, skipped, orders, sell_orders, sell_qty = [], [], [], [], {}
    targets = actions.get("target_value") or {}
    buy_weights, buy_conditions = actions.get("buy_weights"), actions.get("buy_conditions") or []
    mode = "target_value" if targets else ("conditions" if buy_conditions else "lists")

    def skip(sym: str, reason: str) -> None:
        skipped.append({"symbol": sym, "reason": reason})

    def ref_price(sym: str, purpose: str) -> float | None:
        if _valid_price(p := account.ref_prices.get(sym)):
            return p
        skip(sym, f"{purpose}缺参考价（无行情），阻止相关决策")
        return None

    def add(kind, sym, side, qty, price, tv, fees, res=0.0, alloc=None, reason="",
            detail=None, warns=None):
        o = PlannedOrder(len(orders) + 1, kind, sym, side, qty, price, tv, fees, res,
                         dict(alloc or {}), reason, dict(detail or {}), list(warns or []))
        orders.append(o)
        return o

    def emit_sell(sym: str, qty: int, reason: str, detail: dict, full_exit: bool) -> None:
        if (h := account.holding(sym)) is None:
            return skip(sym, "卖出未持仓标的，跳过")
        if h.policy == POLICY_OBSERVE:
            return warnings.append(f"{sym} 为 observe 持仓，策略卖出指令被丢弃")
        if qty > h.shares:
            warnings.append(f"{sym} 卖出 {qty} 股超过持仓 {h.shares} 股，按持仓截断")
            qty = h.shares
        if (price := ref_price(sym, "卖出")) is None:
            return None
        if qty <= 0:
            return skip(sym, "卖出股数不足，跳过")
        tv = qty * price
        o = add(KIND_SELL, sym, SIDE_SELL, qty, price, tv, _est_fees(costs_fn, SIDE_SELL, tv),
                reason=reason, detail={**detail, "full_exit": bool(full_exit)})
        sell_orders.append(o)
        sell_qty[sym] = sell_qty.get(sym, 0) + qty

    buy_reqs: list[tuple] = []
    if targets:
        for sym in sorted(targets):
            target, h = float(targets[sym]), account.holding(sym)
            if (price := ref_price(sym, "调仓")) is None:
                continue
            diff = target - (cur := h.shares * price if h else 0.0)
            if target > 0 and abs(diff) <= config.position_tolerance:
                skip(sym, f"目标 {target:.2f} 与现值 {cur:.2f} 差异在容差内")
            elif h is not None and h.policy == POLICY_OBSERVE:
                warnings.append(f"{sym} 为 observe 持仓，target_value 指令被丢弃")
            elif diff < 0 and h is not None:
                qty = h.shares if target <= 0 else min(_lot_floor(-diff, price), h.shares)
                if qty <= 0:
                    skip(sym, f"减仓金额不足一手（参考价 {price}），跳过")
                else:
                    emit_sell(sym, qty, "TARGET", {"target_value": target}, target <= 0)
            elif diff > 0:
                if h is not None and h.policy == POLICY_EXIT_ONLY:
                    warnings.append(f"{sym} 为 exit_only 持仓，禁止加仓")
                else:
                    buy_reqs.append((sym, diff, "TARGET", {"target_value": target}, False))
    else:
        ss, sr = actions.get("sell_shares") or {}, actions.get("sell_reasons") or {}
        for sym in sorted(actions.get("sell") or []):
            h, q = account.holding(sym), ss.get(sym)
            emit_sell(sym, h.shares if (q is None and h) else (q or 0),
                      sr.get(sym, "MANUAL"), {}, q is None)
        buy_reqs = ([(s, account.total_value * float(buy_weights[s]), "MANUAL",
                      {"weight": buy_weights[s]}, False) for s in sorted(buy_weights)]
                    if buy_weights is not None else
                    [(s, account.total_value / config.max_positions, "MANUAL", {}, True)
                     for s in sorted(actions.get("buy") or [])])

    pool, n_pos, spendable = _ProceedsPool(sell_orders), len(account.holdings), budget.spendable
    rem = [max(spendable - config.cash_buffer, 0.0) if spendable is not None else 0.0]

    def emit_buy(sym, desired, reason, detail, eq_w, n_left, kind, trig_p,
                 fixed_qty=None, contingent=False):
        price = trig_p if trig_p is not None else ref_price(sym, kind)
        if not _valid_price(price):
            return skip(sym, f"{kind}缺参考价（无行情），阻止相关决策") if trig_p else None
        h = account.holding(sym)
        if h is None and n_pos >= config.max_positions:
            warnings.append(f"持仓数已达 max_positions={config.max_positions}，继续新买 {sym}")
        if h is not None and h.policy in (POLICY_OBSERVE, POLICY_EXIT_ONLY):
            return warnings.append(f"{sym} 为 {h.policy} 持仓，买入指令被丢弃")

        def quote(q: int) -> tuple[float, float, float]:
            tv = q * price
            fees = _est_fees(costs_fn, SIDE_BUY, tv)
            return tv, fees, tv + fees

        cash_lim = rem[0]
        qty = fixed_qty if fixed_qty is not None else _lot_floor(desired, price)
        tv, fees, need = quote(qty)
        if qty < LOT_SIZE or tv < config.min_trade_amount:
            return skip(sym, f"买入金额不足（可落实 {desired:.2f}，参考价 {price}）")
        if contingent:
            res = min(need, cash_lim)
            if res < need - 1e-9:
                warnings.append(f"{sym} 条件买入需 {need:.2f}，剩余可预留现金 {cash_lim:.2f}")
            rem[0] -= res
            return add(kind, sym, SIDE_BUY, qty, price, tv, fees, res, reason=reason, detail=detail)
        if eq_w:
            desired = min(desired, (cash_lim + pool.total) / n_left)
        elif buy_weights is not None:
            desired = min(desired, cash_lim + pool.total)
        qty, res, alloc = _lot_floor(desired, price), 0.0, {}
        while qty >= LOT_SIZE:
            tv, fees, need = quote(qty)
            if need <= cash_lim + 1e-9:
                res, alloc = (need if need <= cash_lim else cash_lim), {}
                break
            cand = pool.allocate(need - cash_lim)
            if sum(cand.values()) >= need - cash_lim - 1e-9:
                res, alloc = cash_lim, cand
                break
            qty -= LOT_SIZE
        else:
            tv, fees, need = quote(qty)
            if qty >= LOT_SIZE and tv >= config.min_trade_amount:
                return skip(sym, f"可用现金与卖出回款均不足（需 {need:.2f}）")
        if qty < LOT_SIZE or tv < config.min_trade_amount:
            return skip(sym, f"买入金额不足（可落实 {desired:.2f}，参考价 {price}）")
        rem[0] -= res
        pool.commit(alloc)
        add(kind, sym, SIDE_BUY, qty, price, tv, fees, res, alloc, reason, detail)

    if spendable is None:
        for sym, *_ in buy_reqs:
            skip(sym, f"预算被阻止（{budget.blocked_reason}），买入跳过")
        for cond in buy_conditions:
            skip(cond["symbol"], f"预算被阻止（{budget.blocked_reason}），条件买入跳过")
    else:
        for idx, (sym, desired, reason, detail, eq_w) in enumerate(buy_reqs):
            if sym not in account.ref_prices:
                skip(sym, "买入缺参考价（无行情），阻止相关决策")
            else:
                emit_buy(sym, desired, reason, detail, eq_w, len(buy_reqs) - idx, KIND_BUY, None)
        for cond in buy_conditions:
            sym, ctype = cond["symbol"], cond.get("type", "")
            if ctype not in TRANSLATABLE_ENTRY_CONDITIONS:
                raise UnsupportedConditionError(f"不支持的条件买入 {ctype!r}: {cond!r}")
            price = require_positive_price(cond["price"], f"{ctype}.price")
            sh = int(cond["shares"]) if cond.get("shares") is not None else None
            if (h := account.holding(sym)) is not None and h.policy == POLICY_OBSERVE:
                warnings.append(f"{sym} 为 observe 持仓，条件买入被丢弃")
            else:
                emit_buy(sym, sh * price if sh is not None else float(cond["value"]), ctype,
                         {"type": ctype, "price": price, "value": cond.get("value"), "shares": sh},
                         False, 1, KIND_ENTRY_COND, price, fixed_qty=sh, contingent=True)

    res_tot = sum(o.budget_reserved for o in orders)
    if spendable is not None and res_tot > max(spendable - config.cash_buffer, 0.0) + 1e-6:
        raise PlanStateError(f"预算不变量被违背: 预留 {res_tot:.2f}")

    for sym in sorted(holding_conditions):
        if not (conds := holding_conditions.get(sym) or []):
            continue
        if (h := account.holding(sym)) is None or h.policy == POLICY_OBSERVE:
            warnings.append(f"{sym} 退出条件被丢弃（{'无持仓' if h is None else 'observe'}）")
            continue
        ps, rem_sh, pn = sell_qty.get(sym, 0), h.shares - sell_qty.get(sym, 0), 0
        for cond in conds:
            if (ctype := cond.get("type", "")) not in TRANSLATABLE_EXIT_CONDITIONS:
                raise UnsupportedConditionError(f"不支持的退出条件 {ctype!r}: {cond!r}")
            if rem_sh <= 0:
                warnings.append(f"{sym} 已有整仓卖出计划，后续 {ctype} 撤销")
                continue
            ow = [f"同日已计划卖出 {ps} 股，本单缩减至 {rem_sh} 股"] if ps else []
            price = account.ref_prices.get(sym)
            if ctype == "ML_EXIT":
                ref = price if _valid_price(price) else 0.0
                add(KIND_SELL, sym, SIDE_SELL, rem_sh, ref, rem_sh * ref,
                    _est_fees(costs_fn, SIDE_SELL, rem_sh * ref), reason="ML_EXIT",
                    detail={"model": cond.get("model"), "score": cond.get("score")}, warns=ow)
                sell_qty[sym], rem_sh = h.shares, 0
            else:
                trig = require_positive_price(cond["price"], f"{ctype}.price")
                pn += 1
                add(KIND_PROTECT, sym, SIDE_SELL, rem_sh, price or trig, rem_sh * trig, 0.0,
                    reason=ctype, detail={"type": ctype, "trigger_price": trig,
                                          "exclusive_group": sym}, warns=ow)
        if pn > 1:
            warnings.append(f"{sym} 有 {pn} 个保护单（互斥组 {sym}）：触发其一后撤销其余")
    return PlanDraft(tuple(orders), tuple(skipped), tuple(warnings), budget, mode)

_PLAN_SCHEMA_SQL = _ddl((
    ("plan_meta", f"key VARCHAR PRIMARY KEY, value VARCHAR {_NN}"),
    ("plan_plans", f"plan_id VARCHAR PRIMARY KEY, revision INTEGER {_NN} DEFAULT 1,"
     f" activation_id INTEGER {_NN}, snapshot_id INTEGER {_NN}, signal_date VARCHAR {_NN},"
     f" trade_date VARCHAR {_NN}, expiry_date VARCHAR {_NN}, status VARCHAR {_NN},"
     f" decision_hash VARCHAR {_NN}, decision_json VARCHAR {_NN}, skip_reason {_DVS},"
     f" cash_available_at_accept {_DV0}, reserved_total {_DV0}, created_at VARCHAR {_NN},"
     " accepted_at VARCHAR, superseded_by VARCHAR, UNIQUE(activation_id, signal_date)"),
    ("plan_orders", f"order_id INTEGER PRIMARY KEY, plan_id VARCHAR {_NN},"
     f" client_order_id VARCHAR {_NN} UNIQUE, seq INTEGER {_NN}, kind VARCHAR {_NN},"
     f" symbol VARCHAR {_NN}, side VARCHAR {_NN}, reason {_DVS}, planned_qty BIGINT {_NN},"
     f" ref_price DOUBLE {_NN}, est_value DOUBLE {_NN}, est_fees {_DV0}, budget_reserved {_DV0},"
     f" proceeds_alloc_json VARCHAR {_NN} DEFAULT '{{}}',"
     f" detail_json VARCHAR {_NN} DEFAULT '{{}}',"
     f" warnings_json VARCHAR {_NN} DEFAULT '[]', status VARCHAR {_NN},"
     f" filled_qty BIGINT {_NN} DEFAULT 0, avg_fill_price DOUBLE, filled_fees {_DV0},"
     f" created_at VARCHAR {_NN}, updated_at VARCHAR {_NN}"),
    ("plan_order_events", f"event_id INTEGER PRIMARY KEY, order_id INTEGER {_NN},"
     f" event_at VARCHAR {_NN}, actor VARCHAR {_NN} DEFAULT 'user', event VARCHAR {_NN},"
     f" detail_json VARCHAR {_NN} DEFAULT '{{}}'"),
))
_PLAN_COLS = ("plan_id, revision, activation_id, snapshot_id, signal_date, trade_date,"
              " expiry_date, status, decision_hash, decision_json, skip_reason,"
              " cash_available_at_accept, reserved_total, created_at, accepted_at, superseded_by")
_ORDER_COLS = ("order_id, plan_id, client_order_id, seq, kind, symbol, side, reason,"
               " planned_qty, ref_price, est_value, est_fees, budget_reserved,"
               " proceeds_alloc_json, detail_json, warnings_json, status, filled_qty,"
               " avg_fill_price, filled_fees, created_at, updated_at")
_ORDER_DC_KW = dict(json_cols=(13, 14), tuple_cols=(15,))
class PlanStore(_SqlMixin):
    """计划/订单表（plan_ 前缀）与生命周期状态机。"""
    def __init__(self, ledger: AccountLedger): self.ledger = ledger
    @classmethod
    def attach(cls, ledger: AccountLedger) -> "PlanStore":
        store = cls(ledger)
        with ledger.transaction():
            ledger.connection.execute(_PLAN_SCHEMA_SQL)
            store._check_meta_version("plan_meta", PLAN_SCHEMA_VERSION, PlanStateError, "计划表")
        return store
    def plan(self, plan_id: str) -> Plan:
        if (r := self._select_one("plan_plans", _PLAN_COLS, plan_id=plan_id)) is None:
            raise PlanStateError(f"计划不存在: {plan_id}")
        return Plan(*r, orders=tuple(self.orders(plan_id=plan_id)))
    def plans(self, status: str | None = None, activation_id: int | None = None) -> list[Plan]:
        return [self.plan(r[0]) for r in self._select(
            "plan_plans", "plan_id", "signal_date, plan_id",
            status=status, activation_id=activation_id)]
    def orders(self, plan_id: str | None = None, status: str | None = None) -> list[PlanOrder]:
        return self._all_dc(PlanOrder, "plan_orders", _ORDER_COLS, "plan_id, seq",
                            plan_id=plan_id, status=status, **_ORDER_DC_KW)
    def order(self, client_order_id: str) -> PlanOrder:
        if (o := self._one_dc(PlanOrder, "plan_orders", _ORDER_COLS,
                              client_order_id=client_order_id, **_ORDER_DC_KW)) is None:
            raise PlanStateError(f"订单不存在: {client_order_id}")
        return o
    def order_events(self, limit: int = 500) -> list[dict]:
        return self._row_dicts(
            "SELECT e.event_id, e.order_id, o.client_order_id, e.event_at, e.actor, e.event,"
            " e.detail_json FROM plan_order_events e JOIN plan_orders o ON o.order_id = e.order_id"
            " ORDER BY e.event_id DESC LIMIT ?",
            ("event_id", "order_id", "client_order_id", "at", "actor", "event", "detail"),
            int(limit), json_cols=("detail",))
    def outstanding_reserved(self) -> float:
        marks = ", ".join("?" * len(_ORDER_OPEN))
        return self._scalar(
            f"SELECT COALESCE(SUM(budget_reserved), 0) FROM plan_orders WHERE status IN ({marks})",
            *sorted(_ORDER_OPEN), cast=float)
    def budget_context(self) -> BudgetContext:
        proj, pending = self.ledger.projection(), self.ledger.pending_candidates()
        blocked = (f"存在 {len(pending)} 笔待确认快照差异（id={pending[-1].snapshot_id}）"
                   if pending else f"投影可用现金为负 {proj.cash_available:.2f}"
                   if proj.cash_available < -1e-9 else None)
        return BudgetContext(proj.cash_available, self.outstanding_reserved(), blocked)
    def _expire_planned(self, orders, target: str, now: str, actor: str, reason: str) -> None:
        for o in orders:
            if o.status == ORDER_PLANNED:
                self._transition_order(o, target, now, actor,
                                       {"reason": reason, "released": o.budget_reserved})
    def _plan_ids(self, activation_id, snapshot_id, signal_date, decision_hash):
        return (require_whole_int(activation_id, "activation_id", minimum=1),
                require_whole_int(snapshot_id, "snapshot_id", minimum=1),
                validate_date_format(signal_date, "signal_date"),
                require_text(decision_hash, "decision_hash"))

    def _settle_plan(self, plan: Plan, target: str, reason: str, actor: str,
                     terminal: str) -> Plan:
        self._expire_planned(plan.orders, target, _now_utc(), actor, reason)
        open_any = any(o.status in _ORDER_OPEN for o in self.orders(plan_id=plan.plan_id))
        fill_any = any(o.filled_qty for o in plan.orders)
        st = PLAN_PARTIAL if (fill_any or (terminal == PLAN_EXPIRED and open_any)) else terminal
        self._exec("UPDATE plan_plans SET status = ? WHERE plan_id = ?", st, plan.plan_id)
        return self.plan(plan.plan_id)
    def accept_plan(self, draft: PlanDraft, *, activation_id: int, snapshot_id: int,
                    signal_date: str, trade_date: str, expiry_date: str,
                    decision_hash: str, actor: str = "user") -> Plan:
        if not isinstance(draft, PlanDraft):
            raise PlanValidationError("accept_plan 需要 PlanDraft")
        aid, sid, sig, dhash = self._plan_ids(activation_id, snapshot_id, signal_date,
                                              decision_hash)
        trd = validate_date_format(trade_date, "trade_date")
        exp = validate_date_format(expiry_date, "expiry_date")
        _check_date_order(trd, sig)
        plan_id = "P" + _sha1(f"{aid}|{sig}|{dhash}|{trd}")[:16]
        with self.ledger.transaction():
            conf = self.ledger.confirmed_snapshot()
            if conf is None or conf.snapshot_id != sid:
                raise PlanStateError(
                    f"账户版本变化：基于 {sid}，当前 {conf.snapshot_id if conf else '无'}")
            if (ex := self._select_one(
                    "plan_plans", "plan_id, decision_hash, trade_date, status, snapshot_id",
                    activation_id=aid, signal_date=sig)):
                eid, eh, et, es, esn = ex
                if es == PLAN_SKIPPED:
                    raise PlanConflictError(f"决策日 {sig} 已记录跳过")
                if es in (PLAN_ACTIVE, PLAN_PARTIAL, PLAN_COMPLETED):
                    if esn == sid and (eh != dhash or et != trd):
                        raise PlanConflictError(f"决策日 {sig} 已有不同生效计划 {eid}")
                    return self.plan(eid)
                if es in (PLAN_CANCELLED, PLAN_EXPIRED, PLAN_SUPERSEDED):
                    raise PlanStateError(f"决策日 {sig} 的计划已 {es}——同日不能重建")
                raise PlanConflictError(f"决策日 {sig} 已存在记录（{es}）")
            budget, res_tot = self.budget_context(), sum(o.budget_reserved for o in draft.orders)
            if budget.spendable is not None and res_tot > max(budget.spendable, 0.0) + 1e-6:
                raise PlanStateError(
                    f"接受时预算不足：需 {res_tot:.2f}，可用 {budget.spendable:.2f}")
            now, in_flight = _now_utc(), []
            for (pid,) in self._qa("SELECT plan_id FROM plan_plans WHERE status IN (?, ?)",
                                   PLAN_ACTIVE, PLAN_PARTIAL):
                self._exec("UPDATE plan_plans SET status=?, superseded_by=? WHERE plan_id=?",
                           PLAN_SUPERSEDED, plan_id, pid)
                pos = self.orders(plan_id=pid)
                self._expire_planned(pos, ORDER_EXPIRED, now, actor, "plan_superseded")
                in_flight += [o.client_order_id for o in pos
                              if o.status in (ORDER_SUBMITTED, ORDER_PARTIAL, ORDER_UNKNOWN)]
            dec = {"orders": [o.canonical() for o in draft.orders], "mode": draft.mode,
                   "skipped": [dict(s) for s in draft.skipped], "warnings": list(draft.warnings),
                   "budget": {"cash_available": _r6(budget.cash_available),
                              "outstanding_reserved": _r6(budget.outstanding_reserved),
                              "blocked_reason": budget.blocked_reason}}
            self._insert("plan_plans", plan_id=plan_id, revision=1, activation_id=aid,
                         snapshot_id=sid, signal_date=sig, trade_date=trd, expiry_date=exp,
                         status=PLAN_ACTIVE, decision_hash=dhash, decision_json=_json(dec),
                         cash_available_at_accept=budget.cash_available, reserved_total=res_tot,
                         created_at=now, accepted_at=now)
            for o in draft.orders:
                oid = self._next_id("plan_orders", "order_id")
                self._insert("plan_orders", order_id=oid, plan_id=plan_id,
                             client_order_id=f"{plan_id}#{o.seq:02d}", seq=o.seq, kind=o.kind,
                             symbol=o.symbol, side=o.side, reason=o.reason,
                             planned_qty=o.planned_qty, ref_price=o.ref_price,
                             est_value=o.est_value, est_fees=o.est_fees,
                             budget_reserved=o.budget_reserved,
                             proceeds_alloc_json=_json(o.proceeds_alloc),
                             detail_json=_json(o.detail), warnings_json=_json(o.warnings),
                             status=ORDER_PLANNED, filled_qty=0, avg_fill_price=None,
                             filled_fees=0.0, created_at=now, updated_at=now)
                self._event(oid, "created", now, actor, dict(
                    plan_id=plan_id, kind=o.kind, symbol=o.symbol, qty=o.planned_qty))
            if in_flight:
                logger.warning("计划 %s supersede 时保留在途订单: %s", plan_id, in_flight)
            return self.plan(plan_id)

    def skip_decision(self, *, activation_id: int, snapshot_id: int, signal_date: str,
                      decision_hash: str, reason: str, trade_date: str = "",
                      actor: str = "user") -> Plan:
        aid, sid, sig, dhash = self._plan_ids(activation_id, snapshot_id, signal_date,
                                              decision_hash)
        reason = require_text(reason, "reason")
        trd = validate_date_format(trade_date, "trade_date") if trade_date else ""
        plan_id = "S" + _sha1(f"{aid}|{sig}|{dhash}|skip")[:16]
        with self.ledger.transaction():
            if (ex := self._select_one("plan_plans", "plan_id, skip_reason", plan_id=plan_id)):
                if ex[1] != reason:
                    raise PlanConflictError(f"决策日 {sig} 已有不同原因的跳过记录")
                return self.plan(plan_id)
            if (same := self._select_one("plan_plans", "plan_id, status",
                                         activation_id=aid, signal_date=sig)):
                raise PlanConflictError(f"决策日 {sig} 已有记录（{same[1]}）")
            self._insert("plan_plans", plan_id=plan_id, activation_id=aid, snapshot_id=sid,
                         signal_date=sig, trade_date=trd, expiry_date=trd or sig,
                         status=PLAN_SKIPPED, decision_hash=dhash, decision_json="",
                         skip_reason=reason, created_at=_now_utc())
            return self.plan(plan_id)
    def expire_plans(self, as_of: str, *, actor: str = "user") -> list[Plan]:
        as_of, expired = validate_date_format(as_of, "as_of"), []
        with self.ledger.transaction():
            for (pid,) in self._qa("SELECT plan_id FROM plan_plans WHERE status IN (?, ?)",
                                   PLAN_ACTIVE, PLAN_PARTIAL):
                plan = self.plan(pid)
                if plan.expiry_date < as_of or plan.trade_date < as_of:
                    expired.append(self._settle_plan(plan, ORDER_EXPIRED, "plan_expired",
                                                     actor, PLAN_EXPIRED))
        return expired
    def cancel_plan(self, plan_id: str, *, reason: str, actor: str = "user") -> Plan:
        reason = require_text(reason, "reason")
        with self.ledger.transaction():
            plan = self.plan(plan_id)
            _require_status(plan.status, (PLAN_ACTIVE, PLAN_PARTIAL),
                            f"计划 {plan_id} 状态为 {plan.status}，不能取消")
            if (inf := [o.client_order_id for o in plan.open_orders if o.status != ORDER_PLANNED]):
                raise PlanStateError(f"计划 {plan_id} 存在在途订单 {inf}")
            return self._settle_plan(plan, ORDER_CANCELLED, reason, actor, PLAN_CANCELLED)
    def record_submission(self, client_order_id: str, *, actor: str = "user",
                          note: str = "") -> PlanOrder:
        with self.ledger.transaction():
            o, det = self.order(client_order_id), ({"note": note} if note else {})
            if o.status == ORDER_SUBMITTED:
                self._event(o.order_id, "resubmit_noop", _now_utc(), actor, det)
                return self.order(client_order_id)
            _require_status(o.status, (ORDER_PLANNED,),
                            f"订单 {client_order_id} 状态为 {o.status}，不能提交")
            self._transition_order(o, ORDER_SUBMITTED, _now_utc(), actor, det)
            return self.order(client_order_id)
    def record_fill(self, client_order_id: str, *, date, quantity, price,
                    fee_commission: float = 0.0, fee_tax: float = 0.0,
                    fee_transfer: float = 0.0, fee_other: float = 0.0,
                    source: str, trade_id: str, note: str = "", actor: str = "user",
                    execution_config: ExecutionConfig | None = None) -> PlanOrder:
        qty = require_whole_int(quantity, "quantity", minimum=1)
        prc = require_positive_price(price, "price")
        fvals = (fee_commission, fee_tax, fee_transfer, fee_other)
        for n, v in zip(_FEE_KEYS, fvals):
            require_non_negative(v, n)
        with self.ledger.transaction():
            o, date = self.order(client_order_id), validate_date_format(date, "date")
            plan = self.plan(o.plan_id)
            if date < plan.trade_date:
                raise PlanValidationError(f"成交日期 {date} 早于计划执行日 {plan.trade_date}")
            dup = self.ledger.find_fill(source, trade_id)
            if dup is not None and (
                dup.order_ref == client_order_id and dup.date == date and dup.symbol == o.symbol
                and dup.side == o.side and dup.quantity == qty and abs(dup.price - prc) <= 1e-9
                and all(abs(getattr(dup, k) - v) <= 1e-9 for k, v in zip(_FEE_KEYS, fvals))):
                return self.order(client_order_id)
            _require_status(plan.status, (PLAN_ACTIVE, PLAN_PARTIAL, PLAN_SUPERSEDED),
                            f"计划 {o.plan_id} 状态为 {plan.status}，不能记成交")
            _require_status(o.status, (ORDER_SUBMITTED, ORDER_PARTIAL, ORDER_UNKNOWN),
                            f"订单 {client_order_id} 状态为 {o.status}，不能记成交")
            if (execution_config and execution_config.price_deviation_limit is not None
                    and o.ref_price > 0
                    and abs(prc - o.ref_price) / o.ref_price
                    > execution_config.price_deviation_limit):
                raise PlanValidationError(f"成交价 {prc} 偏离参考价 {o.ref_price} 超过限额")
            if (new_f := o.filled_qty + qty) > o.planned_qty:
                raise PlanValidationError(f"超计划成交: 计划 {o.planned_qty}，本次后 {new_f}")
            self.ledger.record_fill(
                date=date, symbol=o.symbol, side=o.side, quantity=qty, price=prc,
                **dict(zip(_FEE_KEYS, fvals)), source=source, trade_id=trade_id,
                plan_id=o.plan_id, order_ref=client_order_id, external=False, note=note)
            if o.side == SIDE_BUY and o.kind in (KIND_BUY, KIND_ENTRY_COND):
                self.ledger.set_holding_policy(o.symbol, POLICY_MANAGED,
                                               reason=f"plan entry {o.plan_id}",
                                               anchor_date=date, anchor_price=prc)
            fees, now = sum(fvals), _now_utc()
            avg_p = ((o.avg_fill_price or 0.0) * o.filled_qty + prc * qty) / new_f
            st = ORDER_FILLED if new_f == o.planned_qty else ORDER_PARTIAL
            rel = o.budget_reserved if st == ORDER_FILLED else 0.0
            self._exec("UPDATE plan_orders SET status=?, filled_qty=?, avg_fill_price=?,"
                       " filled_fees=filled_fees+?, budget_reserved=budget_reserved-?,"
                       " updated_at=? WHERE order_id=?", st, new_f, avg_p, fees, rel, now,
                       o.order_id)
            self._event(o.order_id, "fill_recorded", now, actor,
                        dict(date=date, quantity=qty, price=prc, fees=fees,
                             status=st, released=rel))
            self._refresh_plan_status(o.plan_id)
            return self.order(client_order_id)
    def _terminal(self, cid: str, target: str, allowed: tuple, reason: str, actor: str,
                  with_qty: bool = False) -> PlanOrder:
        reason = require_text(reason, "reason")
        with self.ledger.transaction():
            o = self.order(cid)
            _require_status(o.status, allowed, f"订单 {cid} 状态为 {o.status}，不能转为 {target}")
            det = {"reason": reason, "released": o.budget_reserved,
                   **({"filled_qty": o.filled_qty, "remaining": o.planned_qty - o.filled_qty}
                      if with_qty else {})}
            self._transition_order(o, target, _now_utc(), actor, det)
            self._refresh_plan_status(o.plan_id)
            return self.order(cid)
    def record_rejection(self, client_order_id: str, *, reason: str,
                         actor: str = "user") -> PlanOrder:
        return self._terminal(client_order_id, ORDER_REJECTED,
                              (ORDER_PLANNED, ORDER_SUBMITTED, ORDER_UNKNOWN), reason, actor)
    def record_cancellation(self, client_order_id: str, *, reason: str,
                            actor: str = "user") -> PlanOrder:
        return self._terminal(client_order_id, ORDER_CANCELLED,
                              (ORDER_SUBMITTED, ORDER_PARTIAL, ORDER_UNKNOWN),
                              reason, actor, with_qty=True)
    def mark_unknown(self, client_order_id: str, *, note: str = "",
                     actor: str = "user") -> PlanOrder:
        with self.ledger.transaction():
            o = self.order(client_order_id)
            _require_status(o.status, (ORDER_SUBMITTED, ORDER_PARTIAL),
                            f"订单 {client_order_id} 状态为 {o.status}，不能标记 unknown")
            self._transition_order(o, ORDER_UNKNOWN, _now_utc(), actor,
                                   {"note": note} if note else {})
            return self.order(client_order_id)
    def resolve_unknown(self, client_order_id: str, status: str, *, fills: list | None = None,
                        reason: str = "", actor: str = "user", source: str = "query",
                        execution_config: ExecutionConfig | None = None) -> PlanOrder:
        if status not in (ORDER_SUBMITTED, ORDER_PARTIAL, ORDER_FILLED,
                          ORDER_CANCELLED, ORDER_REJECTED):
            raise PlanValidationError(f"unknown 核验结果非法: {status!r}")
        with self.ledger.transaction():
            o = self.order(client_order_id)
            _require_status(o.status, (ORDER_UNKNOWN,),
                            f"订单 {client_order_id} 状态为 {o.status}，不是 unknown")
            if status in (ORDER_FILLED, ORDER_PARTIAL):
                for i, fill in enumerate(fills or (), start=1):
                    self.record_fill(
                        client_order_id, date=fill.get("date") or fill.get("trade_date"),
                        quantity=fill["quantity"], price=fill["price"],
                        **{k: fill.get(k, 0.0) for k in _FEE_KEYS}, source=source,
                        trade_id=require_text(fill.get("trade_id") or f"{client_order_id}#q{i}",
                                              "trade_id"),
                        note=fill.get("note", ""), actor=actor, execution_config=execution_config)
                res = self.order(client_order_id)
                if status == ORDER_FILLED and res.status != ORDER_FILLED:
                    raise PlanStateError(f"回报不足（{res.filled_qty}/{res.planned_qty}）")
                return res
            det = ({"resolution": "still_working"} if status == ORDER_SUBMITTED else
                   {"resolution": status, "reason": require_text(reason, "reason") if reason
                    else "", "released": o.budget_reserved})
            self._transition_order(o, status, _now_utc(), actor, det)
            if status != ORDER_SUBMITTED:
                self._refresh_plan_status(o.plan_id)
            return self.order(client_order_id)

    def _transition_order(self, order: PlanOrder, status: str, now: str,
                          actor: str, detail: dict) -> None:
        rel = min(detail.get("released", 0.0) or 0.0, order.budget_reserved)
        self._exec("UPDATE plan_orders SET status=?, budget_reserved=budget_reserved-?,"
                   " updated_at=? WHERE order_id=?", status, rel, now, order.order_id)
        self._event(order.order_id, f"status_{status}", now, actor, detail)
    def _event(self, order_id: int, event: str, now: str, actor: str, detail: dict) -> None:
        self._insert("plan_order_events", event_id=self._next_id("plan_order_events", "event_id"),
                     order_id=order_id, event_at=now, actor=actor, event=event,
                     detail_json=_json(detail))
    def _refresh_plan_status(self, plan_id: str) -> None:
        orders = self.orders(plan_id=plan_id)
        executed = any(o.filled_qty for o in orders)
        if any(o.status in _ORDER_OPEN for o in orders):
            if executed:
                self._exec("UPDATE plan_plans SET status=? WHERE plan_id=? AND status=?",
                           PLAN_PARTIAL, plan_id, PLAN_ACTIVE)
            return
        self._exec("UPDATE plan_plans SET status=? WHERE plan_id=? AND status IN (?, ?)",
                   PLAN_COMPLETED if executed else PLAN_CANCELLED,
                   plan_id, PLAN_ACTIVE, PLAN_PARTIAL)

class ManualExecutor:
    _ACTION_NAMES = {"BUY": "买入", "SELL": "卖出", "ENTRY_COND": "条件买入", "PROTECT": "保护单"}

    def submit(self, order: PlanOrder, **_) -> ExecutionOutcome:
        return ExecutionOutcome(order.client_order_id, ORDER_SUBMITTED)
    def query(self, order: PlanOrder, **_) -> ExecutionOutcome:
        raise PlanStateError(f"手动执行器不支持自动查询（{order.client_order_id}）")
    def _sheet_rows(self, orders) -> list[dict]:
        return [{"client_order_id": getattr(o, "client_order_id", f"#{o.seq:02d}"),
                 "action": self._ACTION_NAMES[o.kind], "symbol": o.symbol,
                 "quantity": o.planned_qty, "ref_price": o.ref_price,
                 "trigger_price": o.detail.get("trigger_price"), "est_value": o.est_value,
                 "est_fees": o.est_fees, "reason": o.reason,
                 "depends_on": sorted(o.proceeds_alloc),
                 "notes": list(o.warnings) + ["以券商可卖数量与实际价格为准"]} for o in orders]
    def instruction_sheet(self, plan: Plan) -> list[dict]:
        return self._sheet_rows(o for o in plan.orders if o.status in _ORDER_OPEN)
    def instruction_sheet_from(self, draft) -> list[dict]: return self._sheet_rows(draft.orders)

class SimulatedExecutor:
    def __init__(self, script: dict | None = None): self.script = dict(script or {})
    @staticmethod
    def _parse_fills(order: PlanOrder, spec: dict, *, with_fees: bool = False) -> tuple:
        return tuple(
            FillReport(int(f["quantity"]), float(f.get("price", order.ref_price)),
                       *((float(f.get(k, 0.0)) for k in _FEE_KEYS) if with_fees else ()))
            for f in spec.get("fills", []) if not with_fees or int(f["quantity"]) > 0)
    def submit(self, order: PlanOrder, **_) -> ExecutionOutcome:
        raw = self.script.get(order.client_order_id, "fill_all")
        spec = {"status": raw} if isinstance(raw, str) else raw
        st = {"fill_all": "filled", "timeout": ORDER_UNKNOWN}.get(
            spec.get("status", "filled"), spec.get("status", "filled"))
        if st == ORDER_UNKNOWN:
            return ExecutionOutcome(order.client_order_id, ORDER_UNKNOWN, reason="提交超时（模拟）")
        if st == ORDER_REJECTED:
            return ExecutionOutcome(order.client_order_id, ORDER_REJECTED,
                                    reason=spec.get("reason", "模拟拒单"))
        fills = self._parse_fills(order, spec, with_fees=True) or (
            FillReport(order.planned_qty, order.ref_price),)
        final = ORDER_FILLED if sum(f.quantity for f in fills) >= order.planned_qty \
            else ORDER_PARTIAL
        return ExecutionOutcome(order.client_order_id, final, fills)
    def query(self, order: PlanOrder, **_) -> ExecutionOutcome:
        spec = self.script.get(order.client_order_id, {}).get("query") or {
            "status": "filled", "fills": [
                {"quantity": order.planned_qty - order.filled_qty, "price": order.ref_price}]}
        st = {"working": ORDER_SUBMITTED}.get(spec.get("status", "filled"),
                                              spec.get("status", "filled"))
        return ExecutionOutcome(order.client_order_id, st, self._parse_fills(order, spec),
                                spec.get("reason", ""))

def gate_order(store: PlanStore, client_order_id: str) -> OrderGate:
    """判定依赖买单的可执行额度；部分回款按比例释放预算。"""
    order = store.order(client_order_id)
    if order.status not in _ORDER_OPEN:
        return OrderGate(client_order_id, False, 0, f"订单已终结（{order.status}）")
    if (rem := order.planned_qty - order.filled_qty) <= 0:
        return OrderGate(client_order_id, False, 0, "订单已全部成交")
    if order.side != SIDE_BUY or not order.proceeds_alloc:
        return OrderGate(client_order_id, True, rem)
    po_map = {f"#{o.seq:02d}": o for o in store.orders(plan_id=order.plan_id)}
    released, unfilled, no_fill = 0.0, [], []
    for cid, amt in sorted(order.proceeds_alloc.items()):
        if (dep := po_map.get(cid)) is None:
            continue
        if dep.planned_qty > 0 and dep.filled_qty > 0:
            released += amt * min(1.0, dep.filled_qty / dep.planned_qty)
        if dep.filled_qty <= 0:
            no_fill.append(cid)
        if dep.filled_qty < dep.planned_qty:
            unfilled.append(cid)
    if no_fill:
        return OrderGate(client_order_id, False, 0, f"依赖卖单 {no_fill} 尚无成交回报")
    spent = order.filled_qty * (order.avg_fill_price or 0.0) + order.filled_fees
    avail = max(0.0, order.budget_reserved + released - spent)
    unit = order.ref_price + order.est_fees / order.planned_qty
    qty = min(int(avail / unit / LOT_SIZE) * LOT_SIZE if unit > 0 else 0, rem)
    if qty < LOT_SIZE:
        extra = f"；未成交依赖卖单 {unfilled}" if unfilled else ""
        return OrderGate(client_order_id, False, 0,
                         f"依赖卖出回款不足一手（可解锁 {avail:.2f}）{extra}")
    return OrderGate(client_order_id, True, qty)

def apply_execution(store: PlanStore, outcome: ExecutionOutcome, *, actor: str = "user",
                    source: str = "simulator", execution_config: ExecutionConfig | None = None,
                    trade_date: str = "") -> list[PlanOrder]:
    cid, o = outcome.client_order_id, store.order(outcome.client_order_id)
    if outcome.status == ORDER_UNKNOWN:
        if o.status == ORDER_PLANNED:
            store.record_submission(cid, actor=actor, note="timeout-after-submit")
        return [store.mark_unknown(cid, note=outcome.reason, actor=actor)]
    if outcome.status == ORDER_REJECTED:
        return [store.record_rejection(cid, reason=outcome.reason or "执行器拒单", actor=actor)]
    if o.status == ORDER_PLANNED:
        store.record_submission(cid, actor=actor)
    o = store.order(cid)
    fdate = trade_date or store.plan(o.plan_id).trade_date
    return [store.record_fill(
        cid, date=fdate, quantity=f.quantity, price=f.price,
        **{k: getattr(f, k) for k in _FEE_KEYS}, source=source, trade_id=f"{cid}#f{i}",
        actor=actor, execution_config=execution_config)
        for i, f in enumerate(outcome.fills, start=1)] or [store.order(cid)]
