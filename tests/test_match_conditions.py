"""Condition order matching tests: stop-loss, take-profit, trailing, limits, slip, vol cap."""
import logging

import pytest

from btcore import limits
from btcore.costs import calc_trade_costs
from btcore.match.conditions import (
    entry_conditions,
    exit_conditions,
    handle_stop_loss,
    handle_take_profit,
)
from btcore.slippage import apply_slippage
from tests.conftest import make_account, make_bar, make_holding

_SYM, _FN = "000001.SZ", (limits.get_limit_prices, calc_trade_costs, apply_slippage)


_SL, _TP = handle_stop_loss, handle_take_profit


@pytest.mark.parametrize("fn, ctype, px, bkw, ok, fpx", [
    (_SL, "STOP_LOSS", 10.5, {"low": 9.5}, True, 10.0),
    (_SL, "STOP_LOSS", 9.8, {"low": 9.5}, True, 9.8),
    (_SL, "STOP_LOSS", 9.0, {"low": 9.5}, False, None),
    (_TP, "TAKE_PROFIT", 12.0, {"open": 12.5, "high": 13.0, "low": 11.0}, True, 12.5),
    (_TP, "TAKE_PROFIT", 13.0, {"open": 12.0, "high": 13.5, "low": 11.5}, True, 13.0),
    (_TP, "TAKE_PROFIT", 15.0, {"open": 12.0, "high": 14.0, "low": 11.0}, False, None),
    (_SL, "TRAILING_TP", 11.0, {"open": 10.5, "high": 10.8, "low": 10.0}, True, 10.5),
    (_SL, "TRAILING_TP", 10.0, {"open": 10.5, "high": 11.0, "low": 9.5}, True, 10.0),
    (_SL, "TRAILING_TP", 9.0, {"high": 11.0, "low": 9.5}, False, None),
])
def test_condition_handlers(fn, ctype, px, bkw, ok, fpx):
    cond = {"type": ctype, "price": px}
    executed, fill_px, _ = fn(make_holding(shares=100, conditions=[cond]), cond, make_bar(**bkw))
    assert executed is ok and (not ok or fill_px == fpx)


def _exit_acc(cash=5000.0, ticks=0, ratio=None, shares=100, locked=False,
              ctype="STOP_LOSS", px=9.5):
    h = make_holding(shares=shares, locked=locked, conditions=[{"type": ctype, "price": px}])
    return make_account(cash=cash, slippage_ticks=ticks, order_volume_ratio=ratio,
                        holdings={_SYM: h})


def test_locked_holding_skipped():
    assert exit_conditions(_exit_acc(locked=True, px=10.5), {_SYM: make_bar(low=9.5)}, *_FN) == []


def test_unregistered_condition_raises():
    with pytest.raises(ValueError, match="UNKNOWN_TYPE"):
        exit_conditions(_exit_acc(ctype="UNKNOWN_TYPE", px=10.0), {_SYM: make_bar(low=9.5)}, *_FN)


def test_condition_sell_blocked_at_limit_down():
    acc = _exit_acc()
    bar = make_bar(open=9.0, pre_close=10.0, up_limit=11.0, down_limit=9.0)
    assert exit_conditions(acc, {_SYM: bar}, *_FN) == [] and _SYM in acc.holdings


@pytest.mark.parametrize("ticks, slip, exp", [(5, 1, 9.49), (5, 0, 9.5), (2, None, 9.48)])
def test_exit_condition_slip_ticks(ticks, slip, exp):
    kw = {} if slip is None else {"slip_ticks": slip}
    bar = make_bar(open=10.0, high=10.2, low=9.4)
    trades = exit_conditions(_exit_acc(ticks=ticks), {_SYM: bar}, *_FN, **kw)
    assert len(trades) == 1 and trades[0].price == exp


def test_exit_conditions_warns_on_volume_cap(caplog):
    acc = _exit_acc(cash=0.0, ratio=0.05, shares=100_000)
    with caplog.at_level(logging.WARNING):
        trades = exit_conditions(acc, {_SYM: make_bar(low=9.4, vol=1000)}, *_FN)
    assert len(trades) == 1 and trades[0].shares == 5000
    assert "成交量约束截断" in caplog.text and "5000/100000" in caplog.text


def test_entry_conditions_warns_on_volume_cap(caplog):
    acc = make_account(cash=1e6, order_volume_ratio=0.05)
    order = {"symbol": _SYM, "type": "LIMIT_BUY", "price": 9.0, "shares": 100_000}
    with caplog.at_level(logging.WARNING):
        trades = entry_conditions(acc, {_SYM: make_bar(open=8.5, high=8.6, low=8.4, vol=1000)},
                                  [order], 10, *_FN)
    assert len(trades) == 1 and trades[0].shares == 5000
    assert "成交量约束截断" in caplog.text and "5000/100000" in caplog.text
