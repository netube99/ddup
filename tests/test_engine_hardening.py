"""Engine hardening tests: soft limits, invalid prices, rounding, validation, rollback."""
import logging
from contextlib import closing

import pandas as pd
import pytest

from btcore.costs import calc_trade_costs
from btcore.database import connect_result_db, init_backtest_db
from btcore.engine import Engine
from btcore.limits import get_limit_prices
from btcore.match import conditions
from btcore.match.manual import manual_buy, manual_sell, rebalance_to_targets
from btcore.provider import DataProvider
from btcore.slippage import apply_slippage
from tests.conftest import MockDataBackend, make_bar, make_holding, make_test_account

NAN, S1, S2, S3 = float("nan"), "000001.SZ", "000002.SZ", "000003.SZ"
_FN = (get_limit_prices, calc_trade_costs, apply_slippage)


class _Duck:
    def __init__(self, actions=None, tick=None, config=None, conds=None, start=None, sel=None):
        self.config, self._tick, self._conds = config or {}, tick, conds or []
        self._actions = actions if actions is not None else {"buy": [], "sell": []}
        self._start, self._sel = start, sel

    def get_universe(self, p, s, e): return None
    def get_factor_universe(self, p, s, e): return None
    def on_fills(self, trades, p): pass
    def on_tick(self, bars, snap, p): return self._tick
    def calc_conditions(self, sym, ep, bar, hd): return self._conds
    def on_start(self, p, first, end_date=None): self._start and self._start(p)
    def select(self, b, s, p): return self._sel(b, s, p) if self._sel else dict(self._actions)


class _NoBarsBackend(MockDataBackend):
    def query_bars(self, symbols, start, end, columns=None):
        return super().query_bars(symbols, start, end, columns).iloc[0:0]


def _hold(sym=S1, shares=1000): return make_holding(symbol=sym, shares=shares, entry_price=10.0)
def _eng(strat=None, be=None, db=":memory:", **kw):
    return Engine(strat or _Duck(), DataProvider(be or MockDataBackend()), db_path=db, **kw)


def _pend(strat, bars=None):
    eng = _eng(strat)
    eng.compute_pending("20240603", bars or {S1: make_bar()}, [])
    return eng


def _status(db: str) -> tuple[str, int]:
    with closing(connect_result_db(db, read_only=True)) as c:
        return (c.execute("SELECT status FROM runs").fetchone()[0],
                c.execute("SELECT COUNT(*) FROM account_daily").fetchone()[0])


def _match(kind, acc, bars):
    if kind == "sell":
        return manual_sell(acc, bars, [S1], *_FN)
    if kind == "buy":
        return manual_buy(acc, bars, [S1], 10, *_FN)
    if kind == "rebalance":
        return rebalance_to_targets(acc, bars, {S1: 0}, 10, *_FN)
    if kind == "exit_cond":
        return conditions.exit_conditions(acc, bars, *_FN)
    order = {"symbol": S1, "type": "LIMIT_BUY", "price": 9.0, "value": 10000}
    return conditions.entry_conditions(acc, bars, [order], 10, *_FN)


class TestMatchAndRunGuards:
    def test_manual_buy_warns_on_max_positions(self):
        acc, bars = make_test_account(cash=1e6), {s: make_bar() for s in (S1, S2, S3)}
        assert (len(manual_buy(acc, bars, list(bars), 2, *_FN)), len(acc.holdings)) == (3, 3)

    def test_manual_buy_no_longer_blocked_by_max_positions(self):
        acc = make_test_account(cash=1e6, holdings={S1: _hold()})
        assert len(manual_buy(acc, {S2: make_bar()}, [S2], 2, *_FN)) == 1 and S2 in acc.holdings

    @pytest.mark.parametrize("kind, cash, held", [
        ("sell", 0.0, True), ("buy", 1e6, False), ("rebalance", 1e6, True)])
    def test_skips_nan_open(self, kind, cash, held):
        acc = make_test_account(cash=cash, holdings={S1: _hold()} if held else {})
        assert _match(kind, acc, {S1: make_bar(open=NAN)}) == [] and acc.cash == cash
        assert not held or acc.holdings[S1].shares == 1000

    def test_settle_ignores_nan_close(self):
        eng = Engine(type("_S", (), {"config": {}})(), None, initial_capital=1e6,
                     db_path=":memory:")
        eng.account.holdings[S1] = _hold()
        with closing(init_backtest_db(":memory:")) as c:
            eng._settle("20240603", {S1: {"close": NAN}}, [], [], c)
        assert eng.account.holdings[S1].last_price == 10.0
        assert eng.account.total_value == eng.account.cash + 10000.0

    def test_limit_rounding_half_up(self):
        assert get_limit_prices(S1, {"pre_close": 10.05}, "20240603") == (11.06, 9.05)

    @pytest.mark.parametrize("target, traded, rem", [(0, 150, None), (500.0, 100, 50)])
    def test_rebalance_odd_lot_exit_vs_partial(self, target, traded, rem):
        acc = make_test_account(cash=0.0, holdings={S1: _hold(shares=150)})
        trades = rebalance_to_targets(acc, {S1: make_bar()}, {S1: target}, 10, *_FN)
        assert trades[0].shares == traded
        assert (S1 not in acc.holdings) if rem is None else (acc.holdings[S1].shares == rem)

    @pytest.mark.parametrize("exc, match", [
        (RuntimeError("boom"), "boom"), (KeyboardInterrupt(), None)])
    def test_run_marks_failed_on_exception(self, tmp_path, exc, match):
        def _boom(*_): raise exc
        db = str(tmp_path / "bt.db")
        with pytest.raises(type(exc), match=match):
            _eng(_Duck(sel=_boom), db=db, initial_capital=1e6).run("20240603", "20240607")
        assert _status(db)[0] == "failed"

    def test_empty_range_fails_fast_not_completed(self, tmp_path):
        db = str(tmp_path / "empty.duckdb")
        with pytest.raises(ValueError, match="无任何行情数据"):
            _eng(be=_NoBarsBackend(), db=db, initial_capital=1e6).run("20240603", "20240607")
        assert _status(db) == ("failed", 0)

    @pytest.mark.parametrize("start, end, msg", [
        ("20240610", "20240603", "开始日晚于结束日"), ("20240608", "20240609", "无交易日")])
    def test_empty_calendar_messages(self, start, end, msg):
        with pytest.raises(ValueError, match=msg) as ei:
            _eng().run(start, end)
        assert start in str(ei.value) and end in str(ei.value)


class TestSelectAndTickValidation:
    @pytest.mark.parametrize("actions, match", [
        ({"buy": [S1, S1], "sell": []}, "重复 symbol"),
        ({"buy": [], "sell": [S1, S1]}, "重复 symbol"),
        ({"buy": [""], "sell": []}, "空元素"),
        ({"target_value": {S1: NAN}}, "target_value"),
        ({"target_value": {S1: -1.0}}, "target_value"),
        ({"target_value": {S1: "1e5"}}, "target_value"),
        ({"target_value": {S1: True}}, "target_value"),
        ({"target_value": {"": 100.0}}, "非空字符串"),
        ({"target_value": [(S1, 100.0)]}, "必须是"),
    ])
    def test_select_invalid_actions_raise(self, actions, match):
        with pytest.raises(ValueError, match=match):
            _pend(_Duck(actions=actions))

    def test_sell_shares_exceeds_holdings_raises(self):
        eng = _eng(_Duck(actions={"buy": [], "sell": [S1], "sell_shares": {S1: 200}}))
        eng.account.holdings[S1] = _hold(shares=100)
        with pytest.raises(ValueError, match="超过当前持仓") as ei:
            eng.compute_pending("20240603", {S1: make_bar()}, [])
        assert all(tok in str(ei.value) for tok in (S1, "200", "100"))

    def test_sell_shares_equal_to_holdings_passes(self):
        eng = _eng(_Duck(actions={"buy": [], "sell": [S1], "sell_shares": {S1: 100}}))
        eng.account.holdings[S1] = _hold(shares=100)
        eng.compute_pending("20240603", {S1: make_bar()}, [])
        assert eng.pending_actions["sell_shares"] == {S1: 100}

    def test_select_non_dict_raises(self):
        with pytest.raises(ValueError, match="必须返回 dict"):
            _pend(_Duck(sel=lambda *_: None))

    def test_select_unknown_key_warns(self, caplog):
        with caplog.at_level(logging.WARNING):
            _pend(_Duck(actions={"buy": [], "sell": [], "buy_condition": [S1]}))
        assert "未知键" in caplog.text

    @pytest.mark.parametrize("tick, match", [
        ([], "on_tick"), ({"buy": [S1]}, "只支持返回 buy_conditions")])
    def test_on_tick_invalid_raises(self, tick, match):
        with pytest.raises(ValueError, match=match):
            _pend(_Duck(tick=tick))

    def test_on_tick_buy_conditions_merged(self):
        order = {"symbol": S2, "type": "LIMIT_BUY", "price": 9.0, "value": 10000}
        eng = _pend(_Duck(tick={"buy_conditions": [order]}), {S1: make_bar(), S2: make_bar()})
        assert [c["symbol"] for c in eng.pending_actions["buy_conditions"]] == [S2]

    def test_condition_missing_price_fails_fast(self):
        eng = _eng(_Duck(conds=[{"type": "STOP_LOSS"}]))
        eng.account.holdings[S1] = _hold()
        with pytest.raises(ValueError, match="缺必填键"):
            eng.compute_pending("20240603", {S1: make_bar()}, [])


class TestClampConfigAndRollback:
    def test_provider_clamp_blocks_future(self):
        prov = DataProvider(MockDataBackend())
        idx = pd.MultiIndex.from_tuples(
            [(d, S1) for d in ("20240501", "20240603", "20240604", "20240605")],
            names=["trade_date", "symbol"])
        prov.attach_bars(pd.DataFrame({"close": [1.0, 2.0, 3.0, 4.0]}, index=idx))
        assert {"20240604", "20240605"} <= set(
            prov.get_historical_bars(None, "20240610", lookback_days=1000)
            .index.get_level_values(0))
        prov.set_as_of("20240604")
        assert set(prov.get_historical_bars(None, "20240610", lookback_days=1000)
                   .index.get_level_values(0)) == {"20240501", "20240603"}

    def test_compute_pending_clamps_passthrough_queries(self):
        seen = {}

        def _probe(b, s, p):
            seen.update(div=p.get_dividends_on_date("20240613"),
                        cal=p.get_calendar("20240603", "20240701"),
                        bars=p.get_engine_bars(None, "20240701"), as_of=p.get_as_of())
            return {"buy": [], "sell": []}

        eng = _eng(_Duck(sel=_probe))
        eng.compute_pending("20240606", {S1: make_bar(date="20240606")}, [])
        assert seen["div"] == {} and seen["cal"] and max(seen["cal"]) <= "20240606"
        assert seen["bars"].index.get_level_values("trade_date").max() <= "20240606"
        assert seen["as_of"] == "20240606" and eng.provider.get_as_of() is None

    def test_on_start_runs_with_clamped_asof(self):
        seen = {}
        _eng(_Duck(start=lambda p: seen.setdefault("as_of", p.get_as_of()))).run(
            "20240603", "20240607")
        assert seen["as_of"] is not None and seen["as_of"] <= "20240603"

    def test_run_idempotent_second_run_resets_account(self):
        eng = _eng(_Duck(actions={"buy": [S1], "sell": []}))
        eng.run("20240603", "20240607")
        first = (eng.account.cash, len(eng.account.holdings))
        assert first[0] < eng.initial_capital
        eng.run("20240603", "20240607")
        assert first == (eng.account.cash, len(eng.account.holdings))

    @pytest.mark.parametrize("key, bads", [
        ("slippage_ticks", (-1, 1.5, "2", True)),
        ("order_volume_ratio", (-0.05, 0, "0.05", True, NAN))])
    def test_config_numeric_invalid_raises(self, key, bads):
        for bad in bads:
            with pytest.raises(ValueError, match=key):
                Engine(_Duck(config={key: bad}), None, db_path=":memory:")

    @pytest.mark.parametrize("key, val, attr, default", [
        ("slippage_ticks", 0, "_slippage_ticks", 2),
        ("order_volume_ratio", 0.05, "order_volume_ratio", None)])
    def test_config_numeric_valid_accepted(self, key, val, attr, default):
        assert getattr(Engine(_Duck(config={key: val}), None, db_path=":memory:"), attr) == val
        assert getattr(Engine(_Duck(config={}), None, db_path=":memory:"), attr) == default

    def test_target_value_valid_and_zero_pass(self):
        eng = _pend(_Duck(actions={"target_value": {S1: 0.0, S2: 50000}}),
                    {S1: make_bar(), S2: make_bar()})
        assert eng.pending_actions["target_value"] == {S1: 0.0, S2: 50000}

    @pytest.mark.parametrize("bad_sym", [123, "", "  "])
    def test_buy_conditions_bad_symbol_fails_fast(self, bad_sym):
        order = {"symbol": bad_sym, "type": "LIMIT_BUY", "price": 9.0, "value": 10000}
        with pytest.raises(ValueError, match="symbol 必须是非空字符串"):
            _pend(_Duck(actions={"buy_conditions": [order]}))

    @pytest.mark.parametrize("name, raises", [("mom20", True), ("ml_alpha", False)])
    def test_factor_plan_closure_check(self, name, raises):
        s = type("_S", (), {"config": {}, "FACTOR_NODES": {},
                            "FACTOR_SPECS": [{"name": name, "weight": 1.0}]})()
        if raises:
            with pytest.raises(ValueError, match="不在 FACTOR_NODES 闭包内"):
                _eng(s)._build_factor_plan()
        else:
            assert isinstance(_eng(s)._build_factor_plan(), dict)

    @pytest.mark.parametrize("kind", ["sell", "buy", "rebalance", "exit_cond", "entry_cond"])
    def test_missing_bar_warns(self, kind, caplog):
        h = _hold()
        if kind == "exit_cond":
            h.conditions = [{"type": "STOP_LOSS", "price": 9.0}]
        acc = make_test_account(
            cash=1e6 if kind in ("buy", "entry_cond") else 0.0,
            holdings={S1: h} if kind in ("sell", "rebalance", "exit_cond") else {})
        with caplog.at_level(logging.WARNING):
            assert _match(kind, acc, {}) == []
        assert "无当日行情" in caplog.text

    def test_restore_state_rolls_back_full_account(self):
        eng = _eng()
        eng.pending_actions = {"buy": [S1], "sell": []}
        eng._save_state()
        eng.account.__dict__.update(cash=0.0, total_value=1.0, daily_pnl=2.0, cumulative_pnl=3.0)
        eng.account.holdings[S1], eng.pending_actions = _hold(), {"buy": [], "sell": []}
        eng.provider.set_as_of("20991231")
        eng._restore_state()
        assert (eng.account.cash, eng.account.total_value) == (eng.initial_capital,) * 2
        assert (eng.account.daily_pnl, eng.account.cumulative_pnl) == (0.0, 0.0)
        assert eng.account.holdings == {} and eng.pending_actions == {"buy": [S1], "sell": []}
        assert eng.provider.get_as_of() is None
