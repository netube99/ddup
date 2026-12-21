"""F-MAT-02 / F-ENG-02: slippage-limit boundary and missing-bar-day regressions."""
import pandas as pd
import pytest

from btcore.backend import DataBackend
from btcore.costs import calc_trade_costs
from btcore.engine import Engine
from btcore.limits import get_limit_prices
from btcore.match.conditions import entry_conditions, exit_conditions
from btcore.match.manual import manual_buy, manual_sell, rebalance_to_targets
from btcore.provider import DataProvider
from btcore.slippage import apply_slippage
from btcore.strategy import Strategy
from tests.conftest import make_account, make_bar, make_holding

SYMBOL, _FN = "000001.SZ", (get_limit_prices, calc_trade_costs, apply_slippage)


@pytest.mark.parametrize("path", ["manual", "target", "condition"])
@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("distance", [0.01, 0.02, 0.03])
def test_slippage_limits_before_account_mutation(path, side, distance):
    buy = side == "BUY"
    px = round((11.0 if buy else 9.0) - (1 if buy else -1) * distance, 2)
    bar = make_bar(open=px, high=11.0, low=9.0, pre_close=10.0, up_limit=11.0, down_limit=9.0)
    holds = {} if buy else {SYMBOL: make_holding(shares=100)}
    acc = make_account(cash=10000.0, holdings=holds, slippage_ticks=0 if path == "condition" else 2)
    bars = {SYMBOL: bar}
    if path == "manual":
        trades = manual_buy(acc, bars, [SYMBOL], 1, *_FN) if buy else manual_sell(
            acc, bars, [SYMBOL], *_FN)
    elif path == "target":
        trades = rebalance_to_targets(acc, bars, {SYMBOL: 1200.0 if buy else 0}, 1, *_FN)
    elif buy:
        order = {"symbol": SYMBOL, "type": "BREAKOUT_BUY", "price": px, "shares": 100}
        trades = entry_conditions(acc, bars, [order], 1, *_FN, slip_ticks=2)
    else:
        holds[SYMBOL].conditions = [{"type": "STOP_LOSS", "price": px}]
        trades = exit_conditions(acc, bars, *_FN, slip_ticks=2)
    if distance <= 0.02:
        assert trades == [] and acc.cash == 10000.0
        assert set(acc.holdings) == (set() if buy else {SYMBOL})
        assert buy or acc.holdings[SYMBOL].shares == 100
        return
    t = trades[0]
    val = t.price * t.shares
    fees = max(val * 0.00015, 5.0) + val * 0.00001 + (0.0 if buy else val * 0.0005)
    net = -(val + fees) if buy else (val - fees)
    assert len(trades) == 1 and t.price == (10.99 if buy else 9.01)
    assert t.net_amount == pytest.approx(net)
    assert t.slippage_amount == pytest.approx(0.02 * t.shares)
    assert acc.cash == pytest.approx(10000.0 + net)


class MissingDayBackend(DataBackend):
    def __init__(self, stk_div=0.0): self.stk_div = stk_div
    def query_bars(self, symbols, start, end, columns=None):
        rows = [{**make_bar(date=d, symbol=SYMBOL, open=10.0, close=10.0, high=10.0, low=10.0,
                            pre_close=10.0, vol=10000.0, up_limit=11.0, down_limit=9.0),
                 "adj_factor": 1.0}
                for d in ("20240531", "20240603", "20240605") if start <= d <= end]
        return pd.DataFrame(rows).set_index(["trade_date", "symbol"])
    def get_calendar(self, start, end):
        return [d for d in ("20240531", "20240603", "20240604", "20240605") if start <= d <= end]
    def get_dividends_on_date(self, d):
        return {SYMBOL: {"cash_div": 0.5, "stk_div": self.stk_div}} if d == "20240604" else {}


_MODE_ACTIONS = {
    "sell": {"buy": [], "sell": [SYMBOL]},
    "target": {"target_value": {SYMBOL: 0}},
    "condition": {"buy_conditions": [{"symbol": "000002.SZ", "type": "LIMIT_BUY",
                                      "price": 10.0, "shares": 100}]},
}


class MissingDayStrategy(Strategy):
    def __init__(self, mode="sell"):
        super().__init__({"initial_capital": 10000.0, "max_positions": 10, "slippage_ticks": 0})
        self.mode, self.decision_dates = mode, []

    def select(self, bars, snapshot, provider):
        self.decision_dates.append(d := provider.get_as_of())
        if d == "20240531":
            return {"buy": [SYMBOL], "sell": []}
        return _MODE_ACTIONS.get(self.mode, {"buy": [], "sell": []}) if d == "20240603" else {
            "buy": [], "sell": []}

    def calc_conditions(self, symbol, entry_price, bar, holding_days):
        return [{"type": "TAKE_PROFIT", "price": 10.0}] if self.mode == "exit_condition" else []


def _run_missing(mode="sell", stk_div=0.0, end="20240604"):
    strat = MissingDayStrategy(mode)
    eng = Engine(strat, DataProvider(MissingDayBackend(stk_div)), db_path=":memory:")
    return eng, strat, eng.run("20240603", end)


@pytest.mark.parametrize("mode", ["sell", "target", "condition", "exit_condition"])
@pytest.mark.parametrize("stk_div", [0.0, 0.4])
def test_missing_day_settles_corporate_and_expires_orders(mode, stk_div):
    eng, strat, res = _run_missing(mode, stk_div, "20240604")
    daily, h = res["account_daily"], eng.account.holdings[SYMBOL]
    assert daily["date"].tolist() == ["20240603", "20240604"]
    assert res["trade_log"].query("side == 'DIV'")["net_amount"].sum() == 40.0
    assert daily.iloc[1]["cash"] - daily.iloc[0]["cash"] == 40.0
    assert res["statistics"]["total_days"] == 2 and strat.decision_dates == ["20240531", "20240603"]
    assert eng.pending_actions == {"buy": [], "sell": []}
    assert h.shares == (100 if stk_div == 0.0 else 140) and h.holding_days == 2
    assert not h.locked and h.conditions == []
    assert daily.iloc[1]["total_value"] == pytest.approx(
        daily.iloc[1]["cash"] + h.shares * h.last_price)


def test_missing_day_stale_sell_does_not_execute_after_resume():
    eng, _, res = _run_missing(end="20240605")
    assert res["trade_log"].query("side == 'SELL'").empty
    assert res["account_daily"]["date"].tolist() == ["20240603", "20240604", "20240605"]
    assert eng.account.holdings[SYMBOL].holding_days == 3


def test_missing_day_prefix_matches_longer_run():
    short, long = _run_missing(end="20240604")[2], _run_missing(end="20240605")[2]
    for k in ("account_daily", "trade_log"):
        pd.testing.assert_frame_equal(short[k], long[k][long[k]["date"] <= "20240604"])
