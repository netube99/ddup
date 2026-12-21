"""Corporate action adjustment tests (stock/cash dividends, tax, combined events, trade_log)."""
from contextlib import closing

import pytest

from btcore import database
from btcore.corporate import adjust, derived_trades
from btcore.engine import Engine
from btcore.provider import DataProvider
from btcore.strategy import Strategy
from tests.conftest import MockDataBackend, make_account, make_holding


class _FakeProvider:
    def __init__(self, dividends):
        self._dividends = dividends

    def get_dividends_on_date(self, date_str):
        return self._dividends.get(date_str, {})


def _setup(entry_date="20240601", div=None, **h_kw):
    h = make_holding(entry_date=entry_date, **h_kw)
    acc = make_account(cash=100_000.0, holdings={h.symbol: h})
    return acc, h, _FakeProvider({"20240615": {h.symbol: div}} if div else {}), []


def test_stk_div_increases_shares():
    acc, h, prov, log = _setup(shares=1000, div={"stk_div": 0.5, "cash_div": 0.0})
    adjust(acc, "20240615", {}, prov, log)
    assert (h.shares, h.cost, len(log), log[0]["type"]) == (1500, 10000.0, 1, "stk_div")


def test_cash_div_with_tax_short_term():
    acc, h, prov, log = _setup(shares=1000, div={"stk_div": 0.0, "cash_div": 0.5})
    adjust(acc, "20240615", {}, prov, log)
    net = 0.5 * 1000 * 0.8
    assert (log[0]["tax_rate"], log[0]["type"]) == (0.20, "cash_div")
    assert (acc.cash, h.cost) == (100_000.0 + net, 10000.0 - net)


def test_cash_div_long_term_no_tax():
    acc, _, prov, log = _setup("20230101", {"stk_div": 0.0, "cash_div": 0.5}, shares=1000)
    adjust(acc, "20240615", {}, prov, log)
    assert log[0]["tax_rate"] == 0.0


def test_missing_dividend_skips():
    acc, h, prov, log = _setup(shares=1000)
    adjust(acc, "20240615", {}, prov, log)
    assert h.shares == 1000 and log == []


def test_engine_logs_stk_div_trade(tmp_path):
    class _Hold(Strategy):
        REQUIRED_FIELDS = ["open", "high", "low", "close", "vol", "adj_factor"]
        def select(self, bars, snap, p): return {"buy": ["920469.BJ"], "sell": []}

    db = str(tmp_path / "run.db")
    Engine(_Hold(config={"max_positions": 5, "initial_capital": 1e5}),
           DataProvider(MockDataBackend()), db_path=db, initial_capital=1e5).run(
        "20240603", "20240612")
    with closing(database.connect_result_db(db, read_only=True)) as conn:
        buy = conn.execute(
            "SELECT shares FROM trade_log WHERE side='BUY' AND symbol='920469.BJ'").fetchone()
        stk = conn.execute("SELECT shares, trigger FROM trade_log WHERE side='STK_DIV'").fetchone()
    assert buy is not None and stk == (int(buy[0] * 1.3), "CORPORATE")


def test_combined_stk_cash_div_uses_pre_split_shares():
    div = MockDataBackend().get_dividends_on_date("20240613")["920089.BJ"]
    assert (div["stk_div"], div["cash_div"]) == (pytest.approx(0.4), pytest.approx(0.12))
    h = make_holding(symbol="920089.BJ", shares=74600, entry_date="20240602",
                     entry_price=13.25, last_price=13.25)
    acc, log = make_account(cash=0.0, holdings={"920089.BJ": h}), []
    adjust(acc, "20240613", {"920089.BJ": {"pre_close": 9.38}},
           _FakeProvider({"20240613": {"920089.BJ": div}}), log)
    c, scale = next(e for e in log if e["type"] == "cash_div"), 9.38 / (9.38 * 1.4 + 0.12)
    assert h.shares == 104440 and c["tax_rate"] == 0.20 and c["gross"] == pytest.approx(8952.0)
    assert (c["net"], acc.cash) == (pytest.approx(7161.60), pytest.approx(7161.60))
    assert (h.entry_price, h.last_price) == (pytest.approx(13.25 * scale),) * 2
    trades = derived_trades(log)
    assert next(t for t in trades if t.side == "DIV").net_amount == pytest.approx(7161.60)
    assert next(t for t in trades if t.side == "STK_DIV").shares == 104440


def test_engine_combined_event_div_trade_log():
    class _HoldOnly(Strategy):
        def select(self, bars, snap, p): return {"buy": [], "sell": []}

    eng = Engine(_HoldOnly(config={}), DataProvider(MockDataBackend()),
                 initial_capital=1e6, db_path=":memory:")
    eng.prepare("20240603", "20240614")
    eng.account.cash = 0.0
    eng.account.holdings["920089.BJ"] = make_holding(
        symbol="920089.BJ", shares=74600, entry_date="20240602",
        entry_price=13.25, last_price=13.25)
    with closing(database.init_backtest_db(":memory:")) as conn:
        eng.step("20240613", eng.bars_by_date["20240613"], conn)
        div_net = conn.execute("SELECT net_amount FROM trade_log WHERE side='DIV'").fetchone()
        stk = conn.execute("SELECT shares FROM trade_log WHERE side='STK_DIV'").fetchone()
    mv = sum(h.shares * h.last_price for h in eng.account.holdings.values())
    assert div_net is not None and div_net[0] == pytest.approx(7161.60)
    assert stk == (104440,) and eng.account.total_value == pytest.approx(eng.account.cash + mv)
