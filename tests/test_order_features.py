"""Order feature tests: sell_shares, buy_conditions, Snapshot, execution_price, buy_weights."""
import pytest

from btcore.costs import calc_trade_costs
from btcore.engine import Engine
from btcore.limits import get_limit_prices
from btcore.match.conditions import entry_conditions
from btcore.match.manual import manual_buy
from btcore.provider import DataProvider
from btcore.slippage import apply_slippage
from tests.conftest import MockDataBackend, make_account, make_bar, make_holding, make_test_account

START, END, S1, S2 = "20240603", "20240607", "000001.SZ", "000002.SZ"
_FN = (get_limit_prices, calc_trade_costs, apply_slippage)


class _S:
    def __init__(self, config=None, universe=None, sel=None, cond=None, fills=None):
        self.config = config or {"slippage_ticks": 0, "max_positions": 10}
        self._u, self._sel, self._cond, self._fills = universe or [S1], sel, cond, fills

    def get_universe(self, p, s, e): return self._u
    def get_factor_universe(self, p, s, e): return None
    def on_start(self, p, first, end_date=None): pass
    def select(self, b, s, p): return self._sel(b, s, p)
    def calc_conditions(self, sym, ep, bar, hd): return self._cond(ep) if self._cond else []
    def on_fills(self, trades, p): self._fills and self._fills(trades)


def _lim(price=10.0, **kw):
    return {"symbol": S1, "type": "LIMIT_BUY", "price": price, **kw}


def _brk(price=10.0, **kw):
    return {"symbol": S1, "type": "BREAKOUT_BUY", "price": price, **kw}


def _run(strategy):
    eng = Engine(strategy, DataProvider(MockDataBackend()), initial_capital=1_000_000)
    return eng, eng.run(START, END)


class TestOrdersAndConditions:
    def test_engine_sell_shares_partial(self):
        sold = False

        def _sel(b, snap, _):
            nonlocal sold
            h = snap.holdings.get(S1)
            if h is None:
                return {"buy": [S1], "sell": []}
            if not sold and h.shares > 100:
                sold = True
                return {"buy": [], "sell": [S1], "sell_shares": {S1: h.shares - 100}}
            return {"buy": [], "sell": []}

        eng, res = _run(_S(sel=_sel))
        h = eng.account.holdings[S1]
        assert len(res["trade_log"][res["trade_log"]["side"] == "SELL"]) == 1
        assert h.shares == 100 and h.cost == pytest.approx(h.entry_price * 100)

    @pytest.mark.parametrize("actions, universe, match", [
        ({"buy": [], "sell": [S1], "sell_shares": {S2: 100}}, [S1], "不在 sell 名单"),
        ({"buy": [], "sell": [S1], "buy_conditions": [_lim(value=1000.0)]}, [S1], "冲突"),
        ({"buy": [], "sell": [], "target_value": {S1: 1000.0},
          "buy_conditions": [_lim(value=1000.0)]}, [S1], "互斥"),
        ({"buy": [], "sell": [], "buy_conditions": [
            {"symbol": S1, "type": "ICEBERG", "price": 10.0, "value": 1000.0}]},
         [S1], "未注册的条件买入类型"),
        ({"buy": [], "sell": [], "buy_conditions": [_lim(value=1000.0, shares=100)]},
         [S1], "恰填一个"),
        ({"buy": [S1, S2], "sell": [], "buy_weights": {S1: 0.2}}, [S1, S2], "与 buy 名单一致"),
    ])
    def test_engine_action_validation_errors(self, actions, universe, match):
        with pytest.raises(ValueError, match=match):
            _run(_S(universe=universe,
                    sel=lambda b, s, p: {"buy": [], "sell": []} if s.holdings else actions))

    @pytest.mark.parametrize("order, bar_kw, exp_px, exp_sh, exp_trig", [
        (_lim(value=5000.0), {"open": 9.5, "low": 9.0, "high": 10.0}, 9.5, None, "LIMIT_BUY"),
        (_lim(value=5000.0), {"open": 10.5, "low": 9.8, "high": 10.6}, 10.0, 500, "LIMIT_BUY"),
        (_lim(value=5000.0), {"open": 10.5, "low": 10.2, "high": 10.6}, None, None, None),
        (_brk(value=5000.0), {"open": 9.8, "low": 9.5, "high": 10.5}, 10.0, None, "BREAKOUT_BUY"),
        (_brk(value=5000.0), {"open": 10.4, "low": 10.1, "high": 10.6}, 10.4, None, "BREAKOUT_BUY"),
        (_brk(value=5000.0), {"open": 11.0, "low": 11.0, "high": 11.0, "up_limit": 11.0,
                              "down_limit": 9.0}, None, None, None),
        (_lim(shares=250), {"open": 9.5, "low": 9.0}, 9.5, 200, "LIMIT_BUY"),
    ])
    def test_entry_conditions_matching(self, order, bar_kw, exp_px, exp_sh, exp_trig):
        acc = make_test_account(cash=100_000.0)
        trades = entry_conditions(acc, {S1: make_bar(**bar_kw)}, [order], 10, *_FN)
        if exp_px is None:
            assert trades == [] and S1 not in acc.holdings
        else:
            assert len(trades) == 1 and (trades[0].price, trades[0].trigger) == (exp_px, exp_trig)
            assert acc.holdings[S1].locked is True
            assert exp_sh is None or trades[0].shares == exp_sh

    @pytest.mark.parametrize("cash, held_sym, max_pos, exp_n", [
        (100_000.0, S2, 1, 1), (1500.0, None, 10, 0), (100_000.0, S1, 10, 0),
    ])
    def test_buy_condition_guards(self, cash, held_sym, max_pos, exp_n):
        acc = make_test_account(cash=cash, holdings=(
            {held_sym: make_holding(symbol=held_sym, shares=100)} if held_sym else {}))
        trades = entry_conditions(acc, {S1: make_bar(open=9.5, low=9.0)},
                                  [_lim(value=5000.0)], max_pos, *_FN)
        assert len(trades) == exp_n and (held_sym != S1 or acc.holdings[S1].shares == 100)

    def test_engine_buy_conditions_e2e(self):
        triggers = []
        eng, res = _run(_S(
            sel=lambda b, s, p: {"buy": [], "sell": []} if S1 in s.holdings else {
                "buy": [], "sell": [], "buy_conditions": [_lim(99999.0, value=50000.0)]},
            fills=lambda trades: triggers.extend(t.trigger for t in trades),
        ))
        assert (res["trade_log"]["trigger"] == "LIMIT_BUY").all()
        assert S1 in eng.account.holdings and "LIMIT_BUY" in triggers

    def test_snapshot_total_value_and_mutation_isolation(self):
        totals = []

        def _sel(b, snap, _):
            totals.append(snap.total_value)
            if (h := snap.holdings.get(S1)) is not None:
                h.shares = 1
            return {"buy": [], "sell": []} if S1 in snap.holdings else {"buy": [S1], "sell": []}

        eng, _ = _run(_S(sel=_sel))
        assert totals[0] == pytest.approx(1e6)
        assert totals[-1] == pytest.approx(eng.account.total_value)
        assert eng.account.holdings[S1].shares > 100


class TestExecutionWeightsAndSlip:
    def test_manual_buy_close_execution(self):
        acc = make_test_account(cash=100_000.0)
        acc.execution_price = "close"
        trades = manual_buy(acc, {S1: make_bar(open=10.0, close=10.5)}, [S1], 10, *_FN)
        assert len(trades) == 1 and trades[0].price == 10.5

    def test_execution_price_config_validation(self):
        with pytest.raises(ValueError, match="execution_price"):
            Engine(_S(config={"execution_price": "vwap"}), DataProvider(MockDataBackend()))

    def test_engine_close_execution_e2e(self):
        eng, res = _run(_S(
            config={"slippage_ticks": 0, "max_positions": 10, "execution_price": "close"},
            sel=lambda b, s, p: {"buy": [] if S1 in s.holdings else [S1], "sell": []},
        ))
        log = res["trade_log"]
        assert len(log) == 1
        exp_px = eng.bars_by_date[log.iloc[0]["date"]].loc[S1]["close"]
        assert log.iloc[0]["price"] == pytest.approx(exp_px)

    def test_manual_buy_with_weights(self):
        acc = make_test_account(cash=100_000.0)
        trades = manual_buy(acc, {S1: make_bar(open=10.0), S2: make_bar(open=20.0)},
                            [S1, S2], 10, *_FN, weights_map={S1: 0.5, S2: 0.1})
        assert [t.shares for t in trades] == [5000, 500]

    @staticmethod
    def _weighted(w):
        def _sel(b, snap, _):
            buy = [s for s in (S1, S2) if s not in snap.holdings]
            return {"buy": buy, "sell": [], "buy_weights": {s: w[s] for s in buy}}
        return _S(universe=[S1, S2], sel=_sel)

    def test_engine_buy_weights_e2e(self):
        log = _run(self._weighted({S1: 0.2, S2: 0.1}))[1]["trade_log"]
        to = dict(zip(log["symbol"], log["turnover"], strict=True))
        assert len(log) == 2 and to[S1] == pytest.approx(to[S2] * 2, rel=0.05)

    def test_buy_weights_sum_over_one_fails(self):
        with pytest.raises(ValueError, match="权重之和"):
            _run(self._weighted({S1: 0.8, S2: 0.5}))

    @pytest.mark.parametrize("acct_ticks, slip_ticks, expected", [(0, 3, 10.03), (2, None, 10.02)])
    def test_entry_condition_slip_ticks(self, acct_ticks, slip_ticks, expected):
        acc = make_account(cash=100_000.0, slippage_ticks=acct_ticks)
        kw = {} if slip_ticks is None else {"slip_ticks": slip_ticks}
        trades = entry_conditions(acc, {S1: make_bar(open=10.5, low=9.8, high=10.6)},
                                  [_lim(value=5000.0)], 10, *_FN, **kw)
        assert len(trades) == 1 and trades[0].price == expected

    @staticmethod
    def _cond_slip(cfg):
        return _S(
            config=cfg, universe=None, cond=lambda ep: [{"type": "STOP_LOSS", "price": ep * 1.5}],
            sel=lambda b, s, _: {"buy": [c[0]], "sell": []}
            if not s.holdings and (c := [x for x in b if x not in s.holdings])
            else {"buy": [], "sell": []},
        )

    def test_engine_condition_slippage_ticks_wiring(self):
        def _t(ticks):
            log = _run(self._cond_slip({"slippage_ticks": 0, "max_positions": 1,
                                        "condition_slippage_ticks": ticks}))[1]["trade_log"]
            return log[log["trigger"] == "STOP_LOSS"]

        base, slipped = _t(0), _t(3)
        assert len(base) > 0 and len(base) == len(slipped)
        for t0, t3 in zip(base.itertuples(), slipped.itertuples(), strict=True):
            assert t0.symbol == t3.symbol and t3.price == pytest.approx(t0.price - 0.03)

    def test_engine_condition_slippage_ticks_validation(self):
        for bad in (-1, 1.5, True):
            with pytest.raises(ValueError, match="condition_slippage_ticks"):
                Engine(self._cond_slip({"slippage_ticks": 0, "max_positions": 10,
                                        "condition_slippage_ticks": bad}),
                       DataProvider(MockDataBackend()))
