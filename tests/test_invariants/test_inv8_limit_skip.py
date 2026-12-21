"""INV8: Limit skip - no BUY when open==limit_up, no SELL when open==limit_down."""
import pytest

from btcore import limits
from btcore.costs import calc_trade_costs
from btcore.match.manual import manual_buy, manual_sell
from btcore.slippage import apply_slippage
from tests.conftest import make_account, make_bar, make_holding

_FN = (limits.get_limit_prices, calc_trade_costs, apply_slippage)


@pytest.mark.parametrize("side, px, exp_n", [("BUY", 11.0, 0), ("SELL", 9.0, 0), ("BUY", 10.5, 1)])
def test_inv8_limit_skip(side, px, exp_n):
    holds = {"TEST.SH": make_holding(symbol="TEST.SH", shares=1000, entry_date="20240101",
                                     last_price=px)} if side == "SELL" else {}
    acc = make_account(cash=1e6, slippage_ticks=0, holdings=holds)
    bars = {"TEST.SH": make_bar(open=px, high=px, low=px, close=px, pre_close=10.0,
                                up_limit=11.0, down_limit=9.0, symbol="TEST.SH")}
    trades = manual_buy(acc, bars, ["TEST.SH"], 10, *_FN) if side == "BUY" else manual_sell(
        acc, bars, ["TEST.SH"], *_FN)
    assert len(trades) == exp_n
    assert not exp_n or (trades[0].side, trades[0].symbol) == (side, "TEST.SH")


@pytest.mark.parametrize("pre_close, expected", [(10.0, (11.0, 9.0)), (float("nan"), (None, None))])
def test_inv8_nan_limits_fallback(pre_close, expected):
    bar = {"up_limit": float("nan"), "down_limit": float("nan"), "pre_close": pre_close}
    assert limits.get_limit_prices("TEST.SH", bar, "20240603") == expected
