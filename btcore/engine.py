import copy
import difflib
import logging
import math
from collections import Counter

import pandas as pd

from btcore import corporate, database, limits, match, stats, types
from btcore.constants import COMMISSION_RATE, MIN_COMMISSION, STAMP_TAX_RATE, TRANSFER_FEE_RATE
from btcore.costs import make_costs_fn
from btcore.factors import plan as fp
from btcore.filters import audit_loss_coverage, filter_required_columns
from btcore.ml import runtime as ml_runtime
from btcore.ml.spec import SCOPE_HOLDING, SCOPE_PANEL
from btcore.provider import DataProvider, benchmark_price_column
from btcore.run_manifest import serialize_run_config
from btcore.slippage import apply_slippage
from btcore.types import bar_get

logger = logging.getLogger(__name__)
_SELECT_KEYS = frozenset({
    "buy", "sell", "buy_conditions", "target_value", "sell_shares", "buy_weights", "sell_reasons",
})
_ENGINE_CONFIG_KEYS = frozenset({
    "slippage_ticks", "condition_slippage_ticks", "order_volume_ratio", "execution_price",
    "initial_capital", "max_positions", "benchmark", "quiet_skips", "ml_log",
    "commission_rate", "min_commission", "stamp_tax_rate", "transfer_fee_rate",
    "conditions", "models_meta",
})
_FEE_DEFAULTS = (
    ("commission_rate", COMMISSION_RATE), ("min_commission", MIN_COMMISSION),
    ("stamp_tax_rate", STAMP_TAX_RATE), ("transfer_fee_rate", TRANSFER_FEE_RATE),
)
_FACTOR_ISSUE_LEVELS = {"warning": logger.warning, "error": logger.error}


def _chk(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _pos(v) -> bool:
    return _is_num(v) and v == v and v > 0


def _nonneg_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _nonempty_str(v) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _shift_days(date_str: str, days: int) -> str:
    return (pd.Timestamp(date_str) - pd.Timedelta(days=days)).strftime("%Y%m%d")


def _validate_engine_config(config: dict) -> None:
    st, cst = config.get("slippage_ticks", 2), config.get("condition_slippage_ticks")
    ovr, ep = config.get("order_volume_ratio"), config.get("execution_price", "open")
    _chk(_nonneg_int(st), f"slippage_ticks 必须是非负整数: {st!r}")
    _chk(cst is None or _nonneg_int(cst),
         f"condition_slippage_ticks 必须是非负整数或 None: {cst!r}")
    _chk(ovr is None or (_is_num(ovr) and math.isfinite(ovr) and 0 < ovr <= 1),
         f"order_volume_ratio 必须是 (0,1] 内的数值或 None: {ovr!r}")
    _chk(ep in ("open", "close"), f"execution_price 只支持 'open'/'close': {ep!r}")
    for key in config:
        if key not in _ENGINE_CONFIG_KEYS and (
            hit := difflib.get_close_matches(key, _ENGINE_CONFIG_KEYS, n=1, cutoff=0.6)
        ):
            logger.warning("config 含未知键 %r（将被忽略，疑似 typo，最接近: %r）", key, hit[0])


def _validate_buy_conditions(conds: list) -> list:
    _chk(isinstance(conds, list), "buy_conditions 必须是订单 dict 的 list")
    for i, o in enumerate(conds):
        _chk(isinstance(o, dict), f"buy_conditions[{i}] 必须是 dict: {o!r}")
        _chk(not (miss := {"symbol", "type", "price"} - set(o)),
             f"buy_conditions[{i}] 缺必填键: {miss}")
        _chk(_nonempty_str(o["symbol"]),
             f"buy_conditions[{i}].symbol 必须是非空字符串: {o['symbol']!r}")
        _chk(_pos(o["price"]), f"buy_conditions[{i}].price 必须是正数: {o['price']!r}")
        has_v, has_s = o.get("value") is not None, o.get("shares") is not None
        _chk(has_v != has_s, f"buy_conditions[{i}] 必须在 value/shares 中恰填一个")
        sz = o["value"] if has_v else o["shares"]
        _chk(_pos(sz), f"buy_conditions[{i}] value/shares 必须是正数: {sz!r}")
    return conds


def _validate_select_actions(actions, on_tick_result, holdings=None):
    _chk(isinstance(actions, dict), f"select() 必须返回 dict，得到 {type(actions).__name__}")
    if unknown := set(actions) - _SELECT_KEYS:
        logger.warning("select() 返回未知键（将被忽略，可能是 typo）: %s", sorted(unknown))
    if on_tick_result is not None:
        _chk(isinstance(on_tick_result, dict), "on_tick() 必须返回 dict 或 None")
        _chk(not (extra := set(on_tick_result) - {"buy_conditions"}),
             f"on_tick() 只支持返回 buy_conditions: {sorted(extra)}")
        if on_tick_result.get("buy_conditions"):
            actions.setdefault("buy_conditions", []).extend(on_tick_result["buy_conditions"])
    bl, sl = actions.get("buy", []), actions.get("sell", [])
    _chk(isinstance(bl, list) and isinstance(sl, list), "select() 的 buy/sell 必须是 list")
    for name, syms in (("buy", bl), ("sell", sl)):
        bad = [s for s in syms if not _nonempty_str(s)]
        _chk(not bad, f"select() 的 {name} 名单含非字符串或空元素: {bad!r}")
        dups = sorted(s for s, n in Counter(syms).items() if n > 1)
        _chk(not dups, f"select() 的 {name} 名单含重复 symbol: {dups}")
    buy, sell = set(bl), set(sl)
    _chk(not (buy & sell), f"同日买卖冲突: {buy & sell}")
    tv_map = actions.get("target_value") or {}
    _chk(isinstance(tv_map, dict), "target_value 必须是 {symbol: 目标市值} 的 dict")
    _chk(not (tv_map and (buy or sell)), "target_value 与 buy/sell 名单互斥, 同日只能用一种")
    for sym, tv in tv_map.items():
        _chk(_nonempty_str(sym), f"target_value 键必须是非空字符串: {sym!r}")
        _chk(_is_num(tv) and math.isfinite(tv) and tv >= 0,
             f"target_value[{sym}] 必须是 ≥0 的有限数值: {tv!r}")
    for name, label in (("sell_shares", "股数"), ("sell_reasons", "原因字符串")):
        mp = actions.get(name) or {}
        _chk(isinstance(mp, dict), f"{name} 必须是 {{symbol: {label}}} 的 dict")
        for sym, val in mp.items():
            _chk(sym in sell, f"{name} 的 {sym} 不在 sell 名单里")
            if name == "sell_shares":
                _chk(isinstance(val, int) and not isinstance(val, bool) and val > 0,
                     f"sell_shares[{sym}] 必须是正整数股数: {val!r}")
                h = holdings.get(sym) if holdings else None
                _chk(h is None or val <= h.shares,
                     f"sell_shares[{sym}] 请求 {val} 股超过当前持仓 {getattr(h, 'shares', 0)} 股")
            else:
                _chk(_nonempty_str(val), f"sell_reasons[{sym}] 必须是非空字符串: {val!r}")
    if (bw := actions.get("buy_weights")) is not None:
        _chk(isinstance(bw, dict), "buy_weights 必须是 {symbol: 权重} 的 dict")
        _chk(set(bw) == buy,
             f"buy_weights 键必须与 buy 名单一致: 多 {set(bw) - buy}, 缺 {buy - set(bw)}")
        for sym, w in bw.items():
            _chk(_pos(w) and w <= 1, f"buy_weights[{sym}] 必须 ∈ (0,1]: {w!r}")
        _chk(sum(bw.values()) <= 1.0 + 1e-10, f"buy_weights 权重之和必须 ≤ 1: {sum(bw.values())}")
    bc = _validate_buy_conditions(actions.get("buy_conditions") or [])
    bc_syms = {o["symbol"] for o in bc}
    _chk(not (bc_syms & sell), f"同日卖出与条件买入冲突: {bc_syms & sell}")
    _chk(not (bc_syms & buy), f"buy 名单与条件买入重复: {bc_syms & buy}")
    _chk(not (bc and tv_map), "target_value 与 buy_conditions 互斥, 同日只能用一种")
    match.conditions.validate_buy_condition_types(bc)
    return actions


def required_bar_columns(strategy, fplan: dict | None = None,
                         backend_columns: set[str] | None = None) -> list[str]:
    """静态推导主面板请求的基础列集合。"""
    cols = set(fp.REQUIRED_BAR_COLUMNS) | set(getattr(strategy, "REQUIRED_FIELDS", None) or [])
    fc = filter_required_columns(getattr(strategy, "FILTER_RULES", None) or {})
    cols |= (fc & backend_columns) if backend_columns is not None else fc
    return fp.expand_columns(cols | (fplan["main_columns"] if fplan else set()))


class _DaySlicer:
    """排序 MultiIndex 面板上的按日懒切片适配器（接口对齐 dict）。"""

    __slots__ = ("_df",)

    def __init__(self, df: pd.DataFrame):
        self._df = df

    def get(self, trade_date: str, default=None):
        try:
            return self._df.loc[trade_date]
        except KeyError:
            return default

    def __getitem__(self, trade_date: str) -> pd.DataFrame:
        return self._df.loc[trade_date]

    def __contains__(self, trade_date: str) -> bool:
        try:
            return self._df.index.get_loc(trade_date) is not None
        except KeyError:
            return False


class Engine:
    """日频回测引擎：预加载、因果撮合、公司行为、估值结算与 DuckDB 落库。"""

    def __init__(self, strategy, provider: DataProvider, initial_capital: float | None = None,
                 db_path: str | None = None, max_positions: int | None = None, debug: bool = False):
        self.strategy, self.provider, self._debug = strategy, provider, debug
        config = strategy.config
        cap = float(initial_capital if initial_capital is not None
                    else config.get("initial_capital", 1_000_000))
        _chk(math.isfinite(cap) and cap > 0, f"initial_capital 必须是正有限数值: {cap!r}")
        max_pos = int(max_positions if max_positions is not None
                      else config.get("max_positions", 20))
        _chk(max_pos > 0, f"max_positions 必须是正整数: {max_pos!r}")
        _validate_engine_config(config)
        bench = config.get("benchmark")
        if bench is None:
            idx_u = (getattr(strategy, "FILTER_RULES", None) or {}).get("index_universe", [])
            bench = idx_u[0] if len(idx_u) == 1 else "000300.SH"
        ml_log = config.get("ml_log")
        if ml_log is not None and str(ml_log).lower() != "full":
            logger.warning("config.ml_log 取值 %r 非法，仅支持 None 或 'full'", ml_log)
        self._run_effective_config = eff = {
            "initial_capital": cap, "max_positions": max_pos, "benchmark": bench or None,
            "execution_price": config.get("execution_price", "open"),
            "slippage_ticks": config.get("slippage_ticks", 2),
            "quiet_skips": bool(config.get("quiet_skips", False)),
            "condition_slippage_ticks": config.get("condition_slippage_ticks"),
            "order_volume_ratio": config.get("order_volume_ratio"), "ml_log": ml_log,
            **{k: float(config.get(k, d)) for k, d in _FEE_DEFAULTS},
        }
        self.initial_capital, self.max_positions, self.benchmark = cap, max_pos, eff["benchmark"]
        self.db_path, self.quiet_skips = db_path or ":memory:", eff["quiet_skips"]
        self._slippage_ticks, self._execution_price = eff["slippage_ticks"], eff["execution_price"]
        self.condition_slippage_ticks = eff["condition_slippage_ticks"]
        self.order_volume_ratio = eff["order_volume_ratio"]
        self._slip_fn, self.costs_fn = apply_slippage, make_costs_fn(config)
        if provider is not None:
            provider.benchmark = self.benchmark
        self.account, self.pending_actions = self._make_account(), {"buy": [], "sell": []}
        self._model_specs = list(getattr(strategy, "MODEL_SPECS", None) or [])
        self._holding_models = [m for m in self._model_specs if m.scope == SCOPE_HOLDING]
        self._ml_log_full = ml_log is not None and str(ml_log).lower() == "full"
        self.run_id, self.bars_df, self.bars_by_date, self._saved_state = 0, None, {}, None

    def _make_account(self) -> types.Account:
        ovr = float(self.order_volume_ratio) if self.order_volume_ratio is not None else None
        acc = types.Account(
            cash=self.initial_capital, initial_capital=self.initial_capital,
            slippage_ticks=self._slippage_ticks, order_volume_ratio=ovr,
            execution_price=self._execution_price,
        )
        acc.total_value = self.initial_capital
        return acc

    def run(self, start: str, end: str) -> dict:
        """执行 [start, end] 完整回测并返回净值、成交、统计与基准序列。"""
        self.run_id, self.account = 0, self._make_account()
        self.pending_actions = {"buy": [], "sell": []}
        self._warn_in_sample_overlap(start, end)
        conn = database.init_backtest_db(self.db_path)
        try:
            cfg_json = serialize_run_config(
                self.strategy, self.initial_capital, self.max_positions, self.benchmark,
                self.provider.backend if self.provider is not None else None,
                effective_config=self._run_effective_config,
            )
            calendar = self.prepare(start, end)
            with database.transaction(conn):
                self.run_id = database.write_run(
                    conn, created_at=pd.Timestamp.now().isoformat(),
                    strategy=self.strategy.__class__.__name__, start_date=start, end_date=end,
                    initial_capital=self.initial_capital, config_json=cfg_json, status="running",
                )
            _chk(any(self.bars_by_date.get(d) is not None for d in calendar),
                 f"回测区间内无任何行情数据（{start} ~ {end}）。请检查数据覆盖范围")
            if prev_day := self.provider.prev_trading_day(calendar[0]):
                self.compute_pending(prev_day)
            for today in calendar:
                if (day_bars := self.bars_by_date.get(today)) is None:
                    logger.warning("[%s] 无行情数据，仅处理公司行为与结算；当日订单失效", today)
                    day_bars = self.bars_df.iloc[:0].droplevel("trade_date")
                self.step(today, day_bars, conn)
            daily_df, trade_df, _ = database.read_run_data(conn, self.run_id)
            _chk(not daily_df.empty,
                 f"回测区间内无任何行情数据（{start} ~ {end}）: account_daily 为空")
            bench_fn = getattr(self.provider.backend, "get_benchmark_bars", None)
            bm = bench_fn(self.benchmark, start, end) if bench_fn and self.benchmark else None
            stats_res = stats.calculate_statistics(
                daily_df, trade_df, bm, holdings=dict(self.account.holdings)
            )
            bm_nav = _extract_benchmark_nav(bm)
            with database.transaction(conn):
                database.write_run_stats(
                    conn, self.run_id,
                    {**stats_res, "benchmark_nav": bm_nav, "benchmark_code": self.benchmark},
                )
                database.update_run_status(conn, self.run_id, "completed")
                database.write_holdings(conn, self.account)
            return {
                "account_daily": daily_df, "trade_log": trade_df,
                "statistics": stats_res, "benchmark_nav": bm_nav, "benchmark_code": self.benchmark,
            }
        except BaseException:
            if self.run_id:
                with database.transaction(conn):
                    database.update_run_status(conn, self.run_id, "failed")
            raise
        finally:
            conn.close()

    def prepare(self, start: str, end: str) -> list[str]:
        """预加载管线：日历、前视锚定、股票池、因子/ML 物化与 on_start。"""
        if (set_div := getattr(self.provider.backend, "set_dividend_bounds", None)) is not None:
            set_div(start, end)
        self.provider.set_as_of(None)
        calendar = self.provider.get_calendar(start, end)
        reason = "开始日晚于结束日" if start > end else "无交易日"
        _chk(bool(calendar), f"日历为空：{start} ~ {end} {reason}")
        self.provider.set_as_of(self.provider.prev_trading_day(calendar[0]) or calendar[0])
        f_syms = self.strategy.get_factor_universe(self.provider, start, end)
        t_syms = self.strategy.get_universe(self.provider, start, end)
        fplan = self._build_factor_plan()
        warmup = fplan["main_days"] if fplan else fp.DEFAULT_WARMUP_DAYS
        anchor = self.provider.get_as_of()
        bc_fn = getattr(self.provider.backend, "backend_bar_columns", None)
        self.provider.set_as_of(None)
        try:
            bars_df = self.provider.get_engine_bars(
                f_syms if f_syms is not None else t_syms, calendar[-1],
                lookback_start=_shift_days(calendar[0], warmup),
                columns=required_bar_columns(self.strategy, fplan, bc_fn() if bc_fn else None),
            )
            bars_df.sort_index(inplace=True)
            fp.validate_required_columns(bars_df)
            fp.derive_fields(bars_df)
            if fplan:
                logger.debug("factor warmup rows: %s", fplan["windows"])
                breadth_df = self._preload_breadth(fplan, calendar)
                fp.ensure_pseudo_columns(bars_df, fplan["needs"], "main",
                                         backend=self.provider.backend, benchmark=self.benchmark)
                fp.materialize(bars_df, breadth_df, fplan)
                for issue in fp.validate_materialization(bars_df, fplan):
                    if (lvl := _FACTOR_ISSUE_LEVELS.get(issue["level"])) is None:
                        logger.warning("[因子验证] 未知 level %r, 按 warning 处理", issue["level"])
                        lvl = logger.warning
                    lvl("[因子验证] %s", issue["message"])
            if self._model_specs:
                ml_runtime.materialize_predictions(bars_df, self._model_specs)
            if f_syms is not None and t_syms is not None:
                bars_df = bars_df[bars_df.index.get_level_values("symbol").isin(set(t_syms))]
                _chk(not bars_df.empty,
                     "factor_universe 裁切后无数据：交易域符号均不在因子计算域内")
            audit_loss_coverage(bars_df, getattr(self.strategy, "FILTER_RULES", None), start, end)
        finally:
            self.provider.set_as_of(anchor)
        self.bars_df, self.bars_by_date = bars_df, _DaySlicer(bars_df)
        self.provider.attach_bars(bars_df)
        self.strategy.on_start(self.provider, calendar[0], end_date=end)
        self.provider.set_as_of(None)
        return calendar

    def _build_factor_plan(self) -> dict | None:
        if not (specs := getattr(self.strategy, "FACTOR_SPECS", None) or []):
            return None
        nodes = getattr(self.strategy, "FACTOR_NODES", None)
        _chk(nodes is not None,
             "FACTOR_SPECS 需要 FACTOR_NODES（请经 btcore.strategy_loader 加载）")
        out = sorted(s["name"] for s in specs
                     if not s["name"].startswith("ml_") and s["name"] not in nodes)
        _chk(not out, f"FACTOR_SPECS 引用的因子不在 FACTOR_NODES 闭包内: {out}")
        return fp.build_factor_plan(nodes, [s["name"] for s in specs])

    def _preload_breadth(self, fplan: dict, calendar: list[str]):
        if not fplan["needs"]["market"]:
            return None
        df = self.provider.get_engine_bars(
            None, calendar[-1], lookback_start=_shift_days(calendar[0], fplan["breadth_days"]),
            columns=fp.expand_columns(fplan["breadth_columns"]),
        )
        df.sort_index(inplace=True)
        fp.derive_fields(df)
        fp.ensure_pseudo_columns(df, fplan["needs"], "breadth",
                                 backend=self.provider.backend, benchmark=self.benchmark)
        return df

    def step(self, today: str, day_bars: pd.DataFrame, conn) -> None:
        """执行单交易日的公司行为、撮合、估值落库与次日决策。"""
        bars_dict, limits_memo = bars_to_dict(day_bars, today), {}

        def memo_limits(symbol, bar, td):
            if (key := (symbol, td)) not in limits_memo:
                limits_memo[key] = limits.get_limit_prices(symbol, bar, td)
            return limits_memo[key]

        self._save_state()
        self.provider.set_as_of(today)
        try:
            with database.transaction(conn):
                corp_log: list = []
                corporate.adjust(self.account, today, bars_dict, self.provider, corp_log)
                corporate.apply_condition_rescale(self.strategy, corp_log)
                m, c, pa, q = match.manual, match.conditions, self.pending_actions, self.quiet_skips
                cst = self.condition_slippage_ticks
                if targets := pa.get("target_value") or {}:
                    sell_tr, buy_tr = [], m.rebalance_to_targets(
                        self.account, bars_dict, targets, self.max_positions,
                        memo_limits, self.costs_fn, self._slip_fn, quiet=q)
                else:
                    sell_tr = m.manual_sell(
                        self.account, bars_dict, pa.get("sell", []), memo_limits, self.costs_fn,
                        self._slip_fn, shares_map=pa.get("sell_shares"), trigger="MANUAL",
                        reasons_map=pa.get("sell_reasons"), quiet=q)
                    buy_tr = m.manual_buy(
                        self.account, bars_dict, pa.get("buy", []), self.max_positions, memo_limits,
                        self.costs_fn, self._slip_fn, weights_map=pa.get("buy_weights"), quiet=q)
                cond_tr = c.exit_conditions(self.account, bars_dict, memo_limits, self.costs_fn,
                                            apply_slippage, quiet=q, slip_ticks=cst)
                entry_tr = c.entry_conditions(
                    self.account, bars_dict, pa.get("buy_conditions") or [], self.max_positions,
                    memo_limits, self.costs_fn, apply_slippage, quiet=q, slip_ticks=cst)
                all_tr = sell_tr + buy_tr + cond_tr + entry_tr
                logger.info("[%s] 当日成交: sell=%d buy=%d cond=%d entry=%d total=%d", today,
                            len(sell_tr), len(buy_tr), len(cond_tr), len(entry_tr), len(all_tr))
                self._settle(today, bars_dict, all_tr, corp_log, conn)
                self.compute_pending(today, bars_dict, all_tr)
                if self._model_specs:
                    self._write_ml_predictions(conn, today, bars_dict)
                if self._debug:
                    self._write_debug_snapshot(conn, today, self.pending_actions, bars_dict)
        except Exception:
            self._restore_state()
            raise

    def _settle(self, today: str, bars_dict: dict, trades: list, corporate_log: list, conn) -> None:
        warn = logger.debug if self.quiet_skips else logger.warning
        value_account(self.account, bars_dict, warn=warn)
        a = self.account
        database.write_daily(conn, self.run_id, today, a.cash, a.total_value, a.daily_pnl,
                             a.cumulative_pnl, self.initial_capital, len(a.holdings))
        derived = corporate.derived_trades(corporate_log)
        database.write_trades(conn, self.run_id, list(trades) + derived)

    def compute_pending(self, calc_date: str, bars_dict: dict | None = None,
                        trades: list | None = None) -> None:
        """决策时点：持仓计日/解锁、holding 模型注入、钩子执行与协议校验。"""
        self.provider.set_as_of(calc_date)
        try:
            for h in self.account.holdings.values():
                h.holding_days += 1
                h.locked = False
            if bars_dict is None:
                view = self.bars_by_date.get(calc_date)
                bars_dict = bars_to_dict(view, calc_date) if view is not None else {}
            if not bars_dict:
                self.pending_actions = {"buy": [], "sell": []}
                for h in self.account.holdings.values():
                    h.conditions = []
                return
            if self._holding_models:
                self._inject_holding_model_scores(bars_dict)
            fills = list(trades) if trades else []
            if callable(on_fills := getattr(self.strategy, "on_fills", None)):
                on_fills(fills, self.provider)
            snap = types.Snapshot(cash=self.account.cash, total_value=self.account.total_value,
                                  holdings=copy.deepcopy(self.account.holdings), trades=fills)
            on_tick = getattr(self.strategy, "on_tick", None)
            tick_res = on_tick(bars_dict, snap, self.provider) if callable(on_tick) else None
            actions = self.strategy.select(bars_dict, snap, self.provider)
            self.pending_actions = _validate_select_actions(
                actions, tick_res, self.account.holdings)
            for sym, h in self.account.holdings.items():
                conds = self.strategy.calc_conditions(
                    sym, h.entry_price, bars_dict.get(sym, {}), h.holding_days)
                _chk(isinstance(conds, list),
                     f"calc_conditions() 必须返回 list[dict]，{sym} 得到 {type(conds).__name__}")
                h.conditions = conds
                match.conditions.validate_condition_types(h.conditions)
        finally:
            self.provider.set_as_of(None)

    def _warn_in_sample_overlap(self, start: str, end: str) -> None:
        for spec in self._model_specs:
            tw = spec.meta.get("train_window") or []
            if len(tw) == 2 and start <= str(tw[1]) and end >= str(tw[0]):
                logger.warning(
                    "模型 %s 训练窗口 [%s, %s] 与回测 [%s, %s] 重叠（样本内乐观偏差风险）",
                    spec.name, tw[0], tw[1], start, end,
                )

    def _inject_holding_model_scores(self, bars_dict: dict) -> None:
        for spec in self._holding_models:
            if not (items := [(s, bars_dict[s], h) for s, h in self.account.holdings.items()
                              if s in bars_dict]):
                continue
            scores = ml_runtime.holding_scores_batch(
                spec, [b for _, b, _ in items], [h for _, _, h in items])
            smap = {s: sc for (s, _, _), sc in zip(items, scores) if sc is not None}
            for s, sc in ml_runtime.apply_post_transform_flat(
                pd.Series(smap), spec.post_transform).to_dict().items():
                bars_dict[s][spec.column] = sc

    def _write_ml_predictions(self, conn, today: str, bars_dict: dict) -> None:
        panel = [m for m in self._model_specs if m.scope == SCOPE_PANEL]
        pa = self.pending_actions
        p_syms = set(bars_dict) if self._ml_log_full else (
            set(self.account.holdings) | set(pa.get("buy", [])) | set(pa.get("sell", []))
            | {o["symbol"] for o in pa.get("buy_conditions") or []}
        )
        rows = [
            (m.name, s, float(sc))
            for specs, syms in ((panel, p_syms), (self._holding_models, self.account.holdings))
            if specs for s in syms if (bar := bars_dict.get(s)) is not None
            for m in specs if (sc := bar.get(m.column)) is not None
        ]
        if rows:
            database.write_ml_predictions(conn, self.run_id, today, rows)

    def _save_state(self) -> None:
        a = self.account
        as_of = self.provider.get_as_of() if self.provider else None
        self._saved_state = (a.cash, copy.deepcopy(a.holdings), a.total_value, a.daily_pnl,
                             a.cumulative_pnl, copy.deepcopy(self.pending_actions), as_of)

    def _restore_state(self) -> None:
        if self._saved_state is not None:
            a = self.account
            (a.cash, a.holdings, a.total_value, a.daily_pnl,
             a.cumulative_pnl, self.pending_actions, as_of) = self._saved_state
            if self.provider is not None:
                self.provider.set_as_of(as_of)

    def _write_debug_snapshot(self, conn, today, pending_actions, bars_dict) -> None:
        a, hd = self.account, {
            s: {"shares": h.shares, "entry_price": h.entry_price,
                "entry_date": h.entry_date, "holding_days": h.holding_days}
            for s, h in self.account.holdings.items()
        }
        rel = (set(hd) | set(pending_actions.get("buy", []))
               | {c["symbol"] for c in pending_actions.get("buy_conditions") or []})
        database.write_debug_snapshot(conn, self.run_id, today, {
            "date": today,
            "account": {"cash": a.cash, "total_value": a.total_value, "n_holdings": len(hd)},
            "pending": {k: pending_actions.get(k, []) for k in ("buy", "sell", "buy_conditions")},
            "holdings_detail": hd,
            "bars_subset": {s: {k: v for k, v in b.items() if not k.startswith("_")}
                            for s in rel if (b := bars_dict.get(s)) is not None},
        })


def _extract_benchmark_nav(bm) -> list[float] | None:
    if bm is None or bm.empty:
        return None
    df = bm.set_index("date") if "date" in bm.columns else bm
    if (col := benchmark_price_column(df)) is None or not (first := float(df[col].iloc[0])) > 0:
        return None
    return (df[col] / first).astype(float).tolist()


def bars_to_dict(day_bars_df: pd.DataFrame, trade_date: str) -> dict:
    res = day_bars_df.to_dict("index")
    for row in res.values():
        row["trade_date"] = trade_date
    return res


def value_account(account, bars_dict: dict, fallback_closes: dict | None = None, warn=None) -> None:
    total = account.cash
    for sym, h in account.holdings.items():
        bar = bars_dict.get(sym)
        close = bar_get(bar, "close")
        if not match.core.is_valid_price(close) and fallback_closes:
            close = fallback_closes.get(sym)
        if match.core.is_valid_price(close):
            h.last_price = close
        elif bar is not None and warn is not None:
            warn("[%s] %s 收盘价非法 (%s), 沿用 last_price=%s",
                 bar.get("trade_date"), sym, close, h.last_price)
        total += h.shares * h.last_price
    prev_cum = account.cumulative_pnl
    account.total_value = total
    account.cumulative_pnl = total - account.initial_capital
    account.daily_pnl = account.cumulative_pnl - prev_cum
