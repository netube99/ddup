"""实盘 V2 策略会话层 — docs/live_redesign.md §4。"""

import hashlib
import inspect
import json
import logging
from dataclasses import dataclass

from btcore.corporate import apply_condition_rescale
from btcore.engine import Engine, bars_to_dict, value_account
from btcore.provider import DataProvider
from btcore.types import Account, Holding, Trade
from research import live_account as _la
from research import live_plan as _lp

_DVS, _NN = _la._DVS, _la._NN
POLICY_MANAGED, POLICY_OBSERVE = _la.POLICY_MANAGED, _la.POLICY_OBSERVE
AccountLedger, LiveAccountError, _SqlMixin = _la.AccountLedger, _la.LiveAccountError, _la._SqlMixin
_dc, _ddl, _json, _now_utc, _sha1 = _la._dc, _la._ddl, _la._json, _la._now_utc, _la._sha1
require_positive_price, require_text, validate_date_format = (
    _la.require_positive_price, _la.require_text, _la.validate_date_format)
AccountView, ExecutionConfig, HoldingView = _lp.AccountView, _lp.ExecutionConfig, _lp.HoldingView
PlanStateError, PlanStore, build_plan = _lp.PlanStateError, _lp.PlanStore, _lp.build_plan

logger = logging.getLogger(__name__)
SESS_SCHEMA_VERSION = 1
ACTIVATION_ACTIVE, ACTIVATION_SUPERSEDED, FAR_END = "active", "superseded", "99991231"

class SessionError(LiveAccountError):
    code = "session"
class SessionValidationError(SessionError):
    code = "validation"
class SessionStateError(SessionError):
    code = "state"

def _ident_matches(self, other) -> bool:
    if self.name != other.name or self.config_hash != other.config_hash:
        return False
    return (self.code_hash == other.code_hash
            if (self.source_kind == other.source_kind and self.code_hash and other.code_hash)
            else True)

StrategyIdentity = _dc("StrategyIdentity", name=str, source_kind=str, source_path=str,
                       code_hash=str, config=dict, config_hash=str, models=(tuple, ()),
                       _module=__name__, _ns={"matches": _ident_matches})
ActivationRecord = _dc("ActivationRecord", activation_id=int, effective_date=str,
                       identity=StrategyIdentity, anchors=dict, status=str, note=str,
                       created_at=str, superseded_by=(int | None, None), _module=__name__)
DecisionView = _dc("DecisionView", activation_id=int, snapshot_id=int, signal_date=str,
                   trade_date=str, expiry_date=str, decision_hash=str, actions=dict,
                   holding_conditions=dict, orders=object, warnings=tuple, replay_days=int,
                   visible_holdings=tuple, total_value=(float, 0.0), is_trial=(bool, False),
                   _module=__name__)

_SESS_SCHEMA_SQL = _ddl((
    ("sess_meta", f"key VARCHAR PRIMARY KEY, value VARCHAR {_NN}"),
    ("sess_activations", f"activation_id INTEGER PRIMARY KEY, effective_date VARCHAR {_NN},"
     f" strategy_name VARCHAR {_NN}, source_kind VARCHAR {_NN}, source_path {_DVS},"
     f" code_hash {_DVS}, config_json VARCHAR {_NN}, config_hash VARCHAR {_NN},"
     f" models_json VARCHAR {_NN} DEFAULT '[]', anchors_json VARCHAR {_NN} DEFAULT '{{}}',"
     f" status VARCHAR {_NN}, note {_DVS}, created_at VARCHAR {_NN}, superseded_by INTEGER"),
    ("sess_decisions", f"decision_id INTEGER PRIMARY KEY, activation_id INTEGER {_NN},"
     f" signal_date VARCHAR {_NN}, snapshot_id INTEGER {_NN}, decision_hash VARCHAR {_NN},"
     f" actions_json VARCHAR {_NN}, plan_id {_DVS}, event VARCHAR {_NN}, created_at VARCHAR {_NN}"),
))
_ACT_COLS = (
    "activation_id, effective_date, strategy_name, source_kind, source_path, code_hash,"
    " config_json, config_hash, models_json, anchors_json, status, note, created_at, superseded_by"
)
_DEC_COLS = ("decision_id, activation_id, signal_date, snapshot_id, decision_hash,"
             " actions_json, plan_id, event, created_at")

@dataclass
class _ReplayResult:
    actions: dict
    conditions: dict
    ref_prices: dict
    total_value: float
    days: int
    warnings: list

class StrategySession(_SqlMixin):
    """策略会话：启用、确定性重放预览、接受/跳过编排。"""

    def __init__(self, ledger: AccountLedger, provider: DataProvider, strategy=None):
        self.ledger, self.provider, self._strategy = ledger, provider, strategy
        self.plans = PlanStore(ledger)
    @classmethod
    def open(cls, ledger: AccountLedger, provider: DataProvider, *,
             strategy=None) -> "StrategySession":
        session = cls(ledger, provider, strategy)
        if ledger.read_only:
            if "sess_activations" not in session._tables():
                raise SessionStateError("只读连接且会话表不存在——先用可写连接 open")
            return session
        with ledger.transaction():
            ledger.connection.execute(_SESS_SCHEMA_SQL)
            session._check_meta_version("sess_meta", SESS_SCHEMA_VERSION,
                                        SessionStateError, "会话表")
            session.plans = PlanStore.attach(ledger)
        return session
    def activate(self, *, effective_date: str, strategy=None, yaml_path: str = "",
                 anchors: dict | None = None, manage_anchored: bool = True,
                 note: str = "") -> ActivationRecord:
        effective_date = validate_date_format(effective_date, "effective_date")
        if (strategy := strategy if strategy is not None else self._strategy) is None:
            raise SessionValidationError("activate 需要 strategy 实例")
        ident = self._identity_of(strategy, yaml_path)
        with self.ledger.transaction():
            if (confirmed := self.ledger.confirmed_snapshot()) is None:
                raise SessionStateError("无确认快照——先导入并确认账户快照")
            if effective_date < confirmed.as_of:
                raise SessionValidationError(
                    f"effective_date {effective_date} 早于确认基准 {confirmed.as_of}")
            if (curr := self.active_activation()) and effective_date < curr.effective_date:
                raise SessionValidationError(
                    f"effective_date {effective_date} 早于当前启用 {curr.effective_date}")
            norm_anchors = self._validate_anchors(anchors or {}, effective_date)
            if manage_anchored:
                for sym, anc in sorted(norm_anchors.items()):
                    self.ledger.set_holding_policy(
                        sym, POLICY_MANAGED, reason=f"activation anchor ({ident.name})",
                        anchor_date=anc["entry_date"], anchor_price=anc["entry_price"])
            aid = self._next_id("sess_activations", "activation_id")
            if curr is not None:
                self._exec("UPDATE sess_activations SET status=?, superseded_by=?"
                           " WHERE activation_id=?", ACTIVATION_SUPERSEDED, aid, curr.activation_id)
            self._insert(
                "sess_activations", activation_id=aid, effective_date=effective_date,
                strategy_name=ident.name, source_kind=ident.source_kind,
                source_path=ident.source_path, code_hash=ident.code_hash,
                config_json=_json(ident.config), config_hash=ident.config_hash,
                models_json=_json(list(ident.models)), anchors_json=_json(norm_anchors),
                status=ACTIVATION_ACTIVE, note=note, created_at=_now_utc())
            record = self._load_activation(aid)
        self._strategy = strategy
        return record

    def _validate_anchors(self, anchors: dict, effective_date: str) -> dict:
        if not isinstance(anchors, dict):
            raise SessionValidationError(f"anchors 必须是 dict: {anchors!r}")
        proj, out = self.ledger.projection(), {}
        for sym, anc in anchors.items():
            sym = require_text(sym, "anchor symbol")
            if not isinstance(anc, dict):
                raise SessionValidationError(f"anchors[{sym}] 必须是 dict: {anc!r}")
            edate = validate_date_format(anc.get("entry_date"), f"anchors[{sym}].entry_date")
            eprice = require_positive_price(anc.get("entry_price"), f"anchors[{sym}].entry_price")
            if edate > effective_date or sym not in proj.holdings:
                raise SessionValidationError(
                    f"anchors[{sym}].entry_date 晚于 {effective_date}"
                    if edate > effective_date else f"anchors 含未持仓标的 {sym}")
            out[sym] = {"entry_date": edate, "entry_price": eprice}
        return out

    def active_activation(self) -> ActivationRecord | None:
        r = self._q1("SELECT activation_id FROM sess_activations WHERE status = ?"
                     " ORDER BY activation_id DESC LIMIT 1", ACTIVATION_ACTIVE)
        return self._load_activation(r[0]) if r else None
    def activations(self) -> list[ActivationRecord]:
        return [self._load_activation(r[0]) for r in self._select(
            "sess_activations", "activation_id", "activation_id")]
    def _load_activation(self, activation_id: int) -> ActivationRecord:
        if (r := self._select_one("sess_activations", _ACT_COLS,
                                  activation_id=activation_id)) is None:
            raise SessionStateError(f"启用记录不存在: {activation_id}")
        ident = StrategyIdentity(r[2], r[3], r[4], r[5], json.loads(r[6]), r[7],
                                 tuple(json.loads(r[8])))
        return ActivationRecord(r[0], r[1], ident, json.loads(r[9]), r[10], r[11], r[12], r[13])

    def _identity_of(self, strategy, yaml_path: str = "") -> StrategyIdentity:
        cls, config = type(strategy), dict(getattr(strategy, "config", {}) or {})
        kind, path = (("yaml", yaml_path) if yaml_path
                      else ("class", inspect.getsourcefile(cls) or ""))
        models = []
        for spec in getattr(strategy, "MODEL_SPECS", None) or []:
            try:
                models.append(spec.run_summary())
            except Exception:  # noqa: BLE001
                models.append({"name": getattr(spec, "name", str(spec))})
        return StrategyIdentity(cls.__name__, kind, path, self._file_hash(path), config,
                                _sha1(_json(config)), tuple(models))

    @staticmethod
    def _file_hash(path: str) -> str:
        try:
            return hashlib.sha256(open(path, "rb").read()).hexdigest() if path else ""
        except OSError:
            return ""
    def _materialize_strategy(self, ident: StrategyIdentity):
        if self._strategy is not None:
            curr = self._identity_of(self._strategy)
            if not ident.matches(curr):
                raise SessionStateError(
                    f"策略版本不一致（{ident.name}/{ident.config_hash[:12]}"
                    f" vs {curr.name}/{curr.config_hash[:12]}）")
            return self._clone_strategy(self._strategy, ident.config)
        if ident.source_kind == "yaml":
            from btcore.strategy_loader import load_strategy

            if self._file_hash(ident.source_path) != ident.code_hash:
                raise SessionStateError(f"策略文件 {ident.source_path} 版本已变化")
            loaded = load_strategy(ident.source_path)
            if _sha1(_json(dict(loaded.config))) != ident.config_hash:
                raise SessionStateError(f"策略配置 {ident.source_path} 已变化")
            return loaded
        raise SessionStateError("无运行时策略句柄且启用记录非 YAML")

    @staticmethod
    def _clone_strategy(src, config: dict):
        clone = type(src)(config=dict(config),
                          factor_specs=list(getattr(src, "FACTOR_SPECS", None) or []),
                          filter_rules=dict(getattr(src, "FILTER_RULES", None) or {}))
        if (nodes := getattr(src, "FACTOR_NODES", None)) is not None:
            clone.FACTOR_NODES = dict(nodes)
        if (specs := getattr(src, "MODEL_SPECS", None) or []):
            clone.MODEL_SPECS = list(specs)
            from btcore.ml import conditions as ml_conditions
            ml_conditions.register()
        return clone
    def _facts_after(self, seed_date: str | None) -> dict:
        cutoff, facts = seed_date or "", {}
        for kind, items in (("flows", self.ledger.cash_flows()),
                            ("adjustments", self.ledger.share_adjustments()),
                            ("fills", self._effective_fills())):
            for item in items:
                if item.superseded_by is None and item.date > cutoff:
                    facts.setdefault(item.date, {"flows": [], "adjustments": [],
                                                 "fills": []})[kind].append(item)
        for day in facts:
            facts[day]["fills"].sort(key=lambda f: f.fill_id)
        return facts

    def compute_preview(self, *, signal_date: str | None = None, trade_date: str | None = None,
                        expiry_date: str | None = None,
                        execution: ExecutionConfig | None = None) -> DecisionView:
        if (act := self.active_activation()) is None:
            raise SessionStateError("无启用策略——先 activate")
        return self._decide(act, signal_date, trade_date, expiry_date, execution)
    def compute_trial(self, strategy, *, effective_date: str | None = None,
                      signal_date: str | None = None, trade_date: str | None = None,
                      expiry_date: str | None = None, anchors: dict | None = None,
                      execution: ExecutionConfig | None = None) -> DecisionView:
        act = self.active_activation()
        if act is None and effective_date is None:
            raise SessionStateError("无启用策略且未指定 effective_date")
        eff = validate_date_format(effective_date or act.effective_date, "effective_date")
        anc = anchors if anchors is not None else (act.anchors if act else {})
        trial = ActivationRecord(0, eff, self._identity_of(strategy), dict(anc),
                                 "trial", "trial", "")
        saved, self._strategy = self._strategy, strategy
        try:
            return self._decide(trial, signal_date, trade_date, expiry_date, execution, True)
        finally:
            self._strategy = saved

    def _decide(self, act: ActivationRecord, signal_date, trade_date, expiry_date,
                execution, is_trial: bool = False) -> DecisionView:
        strategy = self._materialize_strategy(act.identity)
        if (confirmed := self.ledger.confirmed_snapshot()) is None:
            raise SessionStateError("无确认快照——账户基准缺失")
        sig = validate_date_format(signal_date or self._latest_signal_date(act), "signal_date")
        trd = validate_date_format(trade_date or self._next_trading_day(sig), "trade_date")
        exp = validate_date_format(expiry_date or trd, "expiry_date")
        if trd < sig:
            raise SessionValidationError(f"trade_date {trd} 早于 signal_date {sig}")
        replay = self._replay_to(strategy, act, sig)
        acct_view = self._account_view(confirmed.snapshot_id, sig, replay.ref_prices)
        conds = {s: [dict(c) for c in h.conditions] for s, h in replay.conditions.items()}
        cfg = execution or ExecutionConfig(
            max_positions=int(act.identity.config.get("max_positions", 20) or 20))
        draft = build_plan(replay.actions, conds, acct_view, self.plans.budget_context(), cfg)
        dhash = _sha1(_json({
            "trial": is_trial, "activation": act.activation_id,
            "code_hash": act.identity.code_hash, "config_hash": act.identity.config_hash,
            "snapshot": confirmed.snapshot_id, "signal": sig, "trade": trd,
            "actions": replay.actions, "conditions": conds, "orders": draft.fingerprint(),
        }))
        visible = tuple(sorted((s, h.shares) for s, h in replay.conditions.items()))
        return DecisionView(
            act.activation_id, confirmed.snapshot_id, sig, trd, exp, dhash, dict(replay.actions),
            conds, draft, tuple(replay.warnings) + tuple(draft.warnings),
            replay.days, visible, acct_view.total_value, is_trial)
    def _latest_signal_date(self, act: ActivationRecord) -> str:
        for day in reversed(self.provider.get_calendar(act.effective_date, FAR_END)):
            if (f := self.provider.backend.query_bars(None, day, day)) is not None and not f.empty:
                return day
        raise SessionStateError(f"启用日 {act.effective_date} 后无行情日")
    def _next_trading_day(self, day: str) -> str:
        for cand in self.provider.get_calendar(day, FAR_END):
            if cand > day:
                return cand
        raise SessionStateError(f"日历中无晚于 {day} 的交易日")

    def _commit_decision(self, preview: DecisionView, trial_msg: str, event: str,
                         action_fn, *, verify_strategy: bool = False):
        if preview.is_trial:
            raise SessionStateError(trial_msg)
        act = self.active_activation()
        if act is None or act.activation_id != preview.activation_id:
            cur = act.activation_id if act else "无"
            raise PlanStateError(f"预览基于 activation {preview.activation_id}，当前 {cur}")
        if verify_strategy:
            self._materialize_strategy(act.identity)
        with self.ledger.transaction():
            plan = action_fn()
            if not self._select_one("sess_decisions", "decision_id",
                                    activation_id=preview.activation_id,
                                    signal_date=preview.signal_date, event=event):
                self._insert("sess_decisions",
                             decision_id=self._next_id("sess_decisions", "decision_id"),
                             activation_id=preview.activation_id, signal_date=preview.signal_date,
                             snapshot_id=preview.snapshot_id, decision_hash=preview.decision_hash,
                             actions_json=_json(preview.actions), plan_id=plan.plan_id,
                             event=event, created_at=_now_utc())
        return plan

    def accept(self, preview: DecisionView, *, actor: str = "user"):
        return self._commit_decision(
            preview, "试算视图不可接受", "accepted",
            lambda: self.plans.accept_plan(
                preview.orders, activation_id=preview.activation_id,
                snapshot_id=preview.snapshot_id, signal_date=preview.signal_date,
                trade_date=preview.trade_date, expiry_date=preview.expiry_date,
                decision_hash=preview.decision_hash, actor=actor),
            verify_strategy=True)
    def skip(self, preview: DecisionView, *, reason: str, actor: str = "user"):
        return self._commit_decision(
            preview, "试算视图无需跳过", "skipped",
            lambda: self.plans.skip_decision(
                activation_id=preview.activation_id, snapshot_id=preview.snapshot_id,
                signal_date=preview.signal_date, decision_hash=preview.decision_hash,
                reason=reason, trade_date=preview.trade_date, actor=actor))
    def expire_plans(self, as_of: str, *, actor: str = "user"):
        return self.plans.expire_plans(as_of, actor=actor)
    def decisions(self, activation_id: int | None = None) -> list[dict]:
        where = " WHERE activation_id = ?" if activation_id is not None else ""
        params = (activation_id,) if activation_id is not None else ()
        return self._row_dicts(
            f"SELECT {_DEC_COLS} FROM sess_decisions{where} ORDER BY decision_id",
            ("decision_id", "activation_id", "signal_date", "snapshot_id", "decision_hash",
             "actions", "plan_id", "event", "created_at"), *params, json_cols=("actions",))

    def _account_view(self, snapshot_id: int, signal_date: str, ref_prices: dict) -> AccountView:
        proj = self.ledger.projection()
        policies = self.ledger.effective_policies(on_date=signal_date)
        holdings, total = {}, proj.cash
        for sym, ph in proj.holdings.items():
            price, ac = ref_prices.get(sym), ph.avg_cost
            val = ph.shares * price if price else (ph.shares * ac if ac else 0.0)
            holdings[sym] = HoldingView(sym, ph.shares, val, policies.get(sym, POLICY_OBSERVE), ac)
            total += val
        return AccountView(snapshot_id, proj.base_as_of, holdings, ref_prices, total)
    def _entry_info(self, sym: str, anchors: dict, seed_date: str, base_as_of: str, fills: list):
        buys = [f for f in fills if f.symbol == sym and f.side == "BUY"
                and base_as_of < f.date <= seed_date]
        if buys:
            first = min(buys, key=lambda f: (f.date, f.fill_id))
            avg = sum(f.quantity * f.price for f in buys) / sum(f.quantity for f in buys)
            return first.date, avg
        if (anc := anchors.get(sym)):
            return anc["entry_date"], anc["entry_price"]
        p = self.ledger.holding_policy(sym)
        return (p.anchor_date, p.anchor_price) if (p and p.anchor_date and p.anchor_price) else None
    def _effective_fills(self): return [f for f in self.ledger.fills() if f.superseded_by is None]
    def _order_reasons(self) -> dict:
        try:
            return {o.client_order_id: o.reason for o in self.plans.orders()}
        except Exception:  # noqa: BLE001
            return {}

    def _replay_to(self, strategy, act: ActivationRecord, signal_date: str) -> _ReplayResult:
        if not (cal := self.provider.get_calendar(act.effective_date, signal_date)):
            raise SessionValidationError(f"启用日 {act.effective_date} 到 {signal_date} 无交易日")
        seed_date = self.provider.prev_trading_day(cal[0])
        if (confirmed := self.ledger.confirmed_snapshot()) is None:
            raise SessionStateError("无确认快照——账户基准缺失")
        seed_as_of = seed_date or confirmed.as_of
        proj, policies = self.ledger.projection(as_of=seed_as_of), self.ledger.effective_policies(
            on_date=signal_date)
        warnings, observe = [], {}
        acct = self._seed_account(act, proj, policies, seed_date, cal[0],
                                  observe, warnings, self._effective_fills())
        equity = proj.cash + sum(h.shares * (h.entry_price or 0.0) for h in acct.holdings.values())
        if equity <= 0:
            raise SessionStateError(f"回放种子权益非正（cash={proj.cash:.2f}）")
        engine = Engine(strategy, self.provider, initial_capital=equity)
        engine.account = acct
        engine.prepare(cal[0], signal_date)
        facts, reasons, obs_prices = self._facts_after(
            max(seed_as_of, proj.base_as_of)), self._order_reasons(), {}

        def bars_of(day: str) -> dict:
            return bars_to_dict(f, day) if (f := engine.bars_by_date.get(day)) is not None else {}

        if seed_date:
            engine.compute_pending(seed_date, bars_of(seed_date), [])
        for today in cal:
            bars, df = bars_of(today), facts.get(today, {})
            for flow in df.get("flows", ()):
                engine.account.cash += flow.amount
            for adj in df.get("adjustments", ()):
                self._apply_share_adjustment(engine, strategy, observe, adj, warnings)
            self._rescale_price_anchors(engine, strategy, today, bars)
            trades = [self._apply_fill(engine.account, observe, policies, f, reasons)
                      for f in df.get("fills", ())]
            self._update_observe_prices(observe, obs_prices, today)
            value_account(engine.account, bars)
            engine.account.total_value += sum(observe[s] * obs_prices.get(s, 0.0) for s in observe)
            engine.compute_pending(today, bars, trades)
        ref = {**obs_prices, **{s: h.last_price for s, h in engine.account.holdings.items()
                                if h.last_price > 0}}
        ref.update({s: float(b["close"]) for s, b in bars_of(signal_date).items()
                    if b.get("close") and float(b["close"]) > 0})
        return _ReplayResult(dict(engine.pending_actions), dict(engine.account.holdings),
                             ref, engine.account.total_value, len(cal), warnings)

    def _seed_account(self, act: ActivationRecord, proj, policies: dict, seed_date: str | None,
                      replay_start: str, observe: dict, warnings: list, fills: list) -> Account:
        acct = Account(cash=proj.cash, initial_capital=1.0)
        acct.total_value = proj.cash
        for sym, ph in sorted(proj.holdings.items()):
            pol = policies.get(sym, POLICY_OBSERVE)
            if pol == POLICY_OBSERVE:
                observe[sym] = ph.shares
                continue
            if (entry := self._entry_info(sym, act.anchors, seed_date or proj.base_as_of,
                                          proj.base_as_of, fills)) is None:
                warnings.append(f"{sym}（{pol}）缺入场锚点——按 observe 处理")
                observe[sym] = ph.shares
                continue
            edate, eprice = entry
            days = (max(0, len(self.provider.get_calendar(edate, seed_date)) - 1)
                    if (seed_date and edate < seed_date) else 0)
            acct.holdings[sym] = Holding(
                sym, ph.shares, edate, eprice, eprice * ph.shares, eprice,
                days, locked=bool(seed_date and edate >= replay_start))
        return acct

    @staticmethod
    def _apply_fill(acct: Account, observe: dict, policies: dict, fill, reasons: dict) -> Trade:
        sym, qty, price = fill.symbol, int(fill.quantity), float(fill.price)
        fees = fill.fee_commission + fill.fee_tax + fill.fee_transfer + fill.fee_other
        tv, h = qty * price, acct.holdings.get(sym)
        if fill.side == "BUY":
            net = -tv - fees
            if h is not None:
                tot = h.shares + qty
                h.entry_price = (h.entry_price * h.shares + price * qty) / tot
                h.cost, h.shares, h.last_price, h.locked = h.entry_price * tot, tot, price, True
            elif fill.plan_id or policies.get(sym, POLICY_OBSERVE) != POLICY_OBSERVE:
                acct.holdings[sym] = Holding(sym, qty, fill.date, price, tv, price, locked=True)
            else:
                observe[sym] = observe.get(sym, 0) + qty
        else:
            net = tv - fees
            if h is not None:
                h.shares -= qty
                if h.shares <= 0:
                    del acct.holdings[sym]
                else:
                    h.cost = h.entry_price * h.shares
            elif (rem := observe.get(sym, 0) - qty) <= 0:
                observe.pop(sym, None)
            else:
                observe[sym] = rem
        acct.cash += net
        trig = reasons.get(fill.order_ref or "", "MANUAL")
        return Trade(fill.date, sym, fill.side, trig, price, qty, tv,
                     fill.fee_commission + fill.fee_other, fill.fee_tax,
                     fill.fee_transfer, 0.0, net, trig)

    @staticmethod
    def _apply_share_adjustment(engine, strategy, observe: dict, adj, warnings: list) -> None:
        sym, delta, h = adj.symbol, int(adj.delta_shares), engine.account.holdings.get(adj.symbol)
        if h is not None:
            if (new := h.shares + delta) <= 0:
                return engine.account.holdings.pop(sym, None)
            scale = h.shares / new
            h.shares, h.entry_price, h.cost = new, h.entry_price * scale, h.cost * scale
        elif sym in observe:
            if (new := observe[sym] + delta) <= 0:
                return observe.pop(sym, None)
            scale, observe[sym] = observe[sym] / new, new
        else:
            return warnings.append(f"股数调整 {sym} {delta:+d}（{adj.date}）无对应持仓")
        apply_condition_rescale(strategy, [{"symbol": sym, "scale": scale}])
    def _rescale_price_anchors(self, engine, strategy, today: str, bars_dict: dict) -> None:
        if not (divs := self.provider.get_dividends_on_date(today)):
            return
        for sym in list(engine.account.holdings):
            if not (div := divs.get(sym)) or not div.get("cash_div"):
                continue
            if not (pre_c := (bars_dict.get(sym) or {}).get("pre_close", 0.0)) or pre_c <= 0:
                logger.warning("[%s] %s 现金分红缺 pre_close，锚点不重缩放", today, sym)
                continue
            basis = pre_c * (1.0 + (div.get("stk_div", 0) or 0))
            scale = basis / (basis + div["cash_div"])
            h = engine.account.holdings[sym]
            h.entry_price *= scale
            h.cost *= scale
            apply_condition_rescale(strategy, [{"symbol": sym, "scale": scale}])
    def _update_observe_prices(self, observe: dict, obs_prices: dict, today: str) -> None:
        if not observe:
            return
        frame = self.provider.backend.query_bars(sorted(observe), today, today)
        if frame is None or frame.empty:
            return
        for key, row in frame.iterrows():
            if (close := row.get("close")) and float(close) > 0:
                obs_prices[key[1] if isinstance(key, tuple) else key] = float(close)
