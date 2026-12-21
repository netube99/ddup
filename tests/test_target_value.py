"""target_value rebalancing tests: rebalance_to_targets unit tests and Engine e2e."""

import math

import pytest

from btcore.costs import calc_trade_costs
from btcore.engine import Engine
from btcore.limits import get_limit_prices
from btcore.match.manual import rebalance_to_targets
from btcore.provider import DataProvider
from btcore.slippage import apply_slippage
from tests.conftest import MockDataBackend, make_bar, make_holding, make_test_account

_S1, _S2, _S3 = "000001.SZ", "000002.SZ", "000003.SZ"
_FUNCS = (get_limit_prices, calc_trade_costs, apply_slippage)


@pytest.mark.parametrize("target, exp_shares, rem_shares, rem_cost", [
    pytest.param(5000.0, 500, 500, 5000.0, id="partial_sell"),
    pytest.param(0.0, 1000, None, None, id="full_clear"),
])
def test_rebalance_sell_targets(target, exp_shares, rem_shares, rem_cost):
    acc = make_test_account(cash=0.0, holdings={_S1: make_holding()})
    trades = rebalance_to_targets(acc, {_S1: make_bar(open=10.0)}, {_S1: target}, 10, *_FUNCS)
    assert len(trades) == 1 and trades[0].shares == exp_shares
    if rem_shares is None:
        assert _S1 not in acc.holdings
    else:
        assert (trades[0].side, trades[0].trigger) == ("SELL", "TARGET")
        assert acc.holdings[_S1].shares == rem_shares
        assert acc.holdings[_S1].cost == pytest.approx(rem_cost)
        assert acc.cash == pytest.approx(trades[0].net_amount)


def test_add_to_existing_weighted_entry_price():
    acc = make_test_account(cash=100_000.0, holdings={
        _S1: make_holding(shares=100, entry_price=9.0, last_price=10.0)})
    trades = rebalance_to_targets(acc, {_S1: make_bar(open=10.0)}, {_S1: 3000.0}, 10, *_FUNCS)
    h, t = acc.holdings[_S1], trades[0]
    assert len(trades) == 1 and (t.side, t.trigger, t.shares) == ("BUY", "TARGET", 200)
    assert h.shares == 300 and h.cost == pytest.approx(2900.0)
    assert h.entry_price == pytest.approx(h.cost / h.shares) and h.locked is True


def test_unlisted_holding_untouched():
    acc = make_test_account(cash=100_000.0, holdings={_S2: make_holding(symbol=_S2, shares=100)})
    rebalance_to_targets(acc, {_S1: make_bar(), _S2: make_bar()}, {_S1: 5000.0}, 10, *_FUNCS)
    assert (acc.holdings[_S2].shares, acc.holdings[_S2].cost) == (100, 1000.0)


def test_rebalance_no_longer_blocked_by_max_positions():
    acc = make_test_account(cash=100_000.0)
    bars = {s: make_bar() for s in (_S1, _S2, _S3)}
    trades = rebalance_to_targets(acc, bars, {s: 5000.0 for s in bars}, 2, *_FUNCS)
    assert (len(acc.holdings), len(trades)) == (3, 3)


def test_rebalance_skips_when_cash_insufficient():
    acc = make_test_account(cash=1500.0)
    assert rebalance_to_targets(acc, {_S1: make_bar(open=10.0)}, {_S1: 5000.0}, 10, *_FUNCS) == []


class _TargetValueStrategy:
    def __init__(self, mix_buy=False):
        self.config, self._mix_buy = {"slippage_ticks": 0, "max_positions": 10}, mix_buy

    def get_universe(self, provider, start, end): return [_S1]
    def get_factor_universe(self, provider, start, end): return None
    def on_start(self, provider, first_date, end_date=None): pass
    def calc_conditions(self, symbol, entry_price, bar, holding_days): return []

    def select(self, bars, snapshot, provider):
        return {"buy": [_S1] if self._mix_buy else [], "sell": [], "target_value": {_S1: 50000.0}}


def test_engine_target_value_e2e():
    eng = Engine(_TargetValueStrategy(), DataProvider(MockDataBackend()), initial_capital=1_000_000)
    log = eng.run("20240603", "20240607")["trade_log"]
    acct = eng.account
    mv = sum(h.shares * h.last_price for h in acct.holdings.values())
    assert len(log) > 0 and (log["trigger"] == "TARGET").all()
    assert math.isclose(acct.cash + mv, acct.total_value, rel_tol=1e-6) and _S1 in acct.holdings


def test_target_value_mutex_with_buy_sell():
    eng = Engine(_TargetValueStrategy(mix_buy=True), DataProvider(MockDataBackend()),
                 initial_capital=1_000_000)
    with pytest.raises(ValueError, match="互斥"):
        eng.run("20240603", "20240607")
