"""INV6: Corporate action consistency - shares x price conserved through dividends/splits."""
import math

from btcore import corporate
from tests.conftest import make_account, make_holding


class _StubProvider:
    def __init__(self, today, divs): self._today, self._divs = today, divs
    def get_dividends_on_date(self, d): return self._divs if d == self._today else {}


def _adjust(sym, shares, entry_date, price, today, bar, div, cash=1e6):
    h = make_holding(symbol=sym, shares=shares, entry_date=entry_date,
                     entry_price=price, last_price=price, locked=False)
    acc = make_account(cash=cash, initial_capital=cash or shares * price, holdings={sym: h})
    corporate.adjust(acc, today, {sym: {"symbol": sym, "trade_date": today, **bar}},
                     _StubProvider(today, {sym: div}), [])
    return acc, h


def test_inv6_corp_consistency_stk_div():
    _, h = _adjust("920478.BJ", 300, "20240520", 10.0, "20240603",
                   {"open": 10.0, "close": 10.0, "high": 10.0, "low": 10.0, "pre_close": 10.0,
                    "open_hfq": 10.0, "close_hfq": 10.0, "up_limit": 11.0, "down_limit": 9.0},
                   {"stk_div": 0.4, "cash_div": 0.0})
    assert h.shares == int(300 * 1.4)
    assert math.isclose(3000.0, h.shares * h.last_price, rel_tol=1e-10)


def test_inv6_corp_cash_div_holding_cost():
    acc, h = _adjust("TEST.SH", 1000, "20240101", 10.0, "20240603",
                     {"close": 10.0}, {"stk_div": 0.0, "cash_div": 0.5})
    assert acc.cash == 1e6 + 450.0 and h.cost == 9550.0  # 154d -> 10% tax


def test_inv6_combined_stk_cash_event_identity():
    acc, h = _adjust("920089.BJ", 74_600, "20240602", 13.25, "20240613",
                     {"open": 9.48, "close": 9.05, "pre_close": 9.38},
                     {"stk_div": 0.4, "cash_div": 0.12}, cash=0.0)
    tax = 0.12 * 74_600 * 0.20
    assert h.shares == 104_440 and math.isclose(acc.cash, 7161.60, rel_tol=1e-12)
    assert math.isclose(h.last_price, 13.25 * 9.38 / (9.38 * 1.4 + 0.12), rel_tol=1e-12)
    assert math.isclose(acc.cash + h.shares * h.last_price + tax, 74_600 * 13.25, rel_tol=1e-5)
