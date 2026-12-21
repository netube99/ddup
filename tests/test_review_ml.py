"""ML subsystem review tests: ret_from_entry replay parity with engine."""

import json

import pandas as pd
import pytest

from btcore.engine import Engine
from btcore.factors.library import load_library
from btcore.ml import dataset
from btcore.ml.labels import build_guard_samples, extract_trade_pairs
from btcore.provider import DataProvider
from btcore.strategy import Strategy
from tests.conftest import MockDataBackend, make_spec
from tests.test_ml import _db, _query


def _sym_panel(dates, closes, pre_close=10.0, sym="X"):
    idx = pd.MultiIndex.from_tuples([(d, sym) for d in dates], names=["trade_date", "symbol"])
    return pd.DataFrame({"mom20": 1.0, "close": closes, "pre_close": pre_close}, index=idx)

def _check_ret_path(tmp_path, rows, dates, closes, entry_at):
    pairs = extract_trade_pairs(_db(tmp_path, rows))
    s = build_guard_samples(_sym_panel(dates, closes), pairs, make_spec(), lookahead=0)
    by_d = dict(zip(s["trade_date"], s["ret_from_entry"]))
    assert len(pairs) == 1
    for i, (d, c) in enumerate(zip(dates[:-1], closes[:-1])):
        assert by_d[d] == pytest.approx(c / entry_at(i) - 1), d

def test_pyramid_and_cash_div_entry_paths(tmp_path):
    _check_ret_path(
        tmp_path,
        [("20240102", "X", "BUY", "MANUAL", 10, 100, -1000.),
         ("20240103", "X", "BUY", "TARGET", 12, 100, -1200.),
         ("20240110", "X", "SELL", "MANUAL", 9, 200, 1800.)],
        ["20240102", "20240103", "20240104", "20240105", "20240108", "20240109", "20240110"],
        [11.0, 11.5, 12.0, 12.5, 12.0, 11.0, 10.0], lambda i: 10.0 if i == 0 else 11.0,
    )
    _check_ret_path(
        tmp_path,
        [("20240102", "X", "BUY", "MANUAL", 10, 100, -1000.),
         ("20240110", "X", "DIV", "CORPORATE", 0, 0, 40.),
         ("20240115", "X", "SELL", "MANUAL", 9, 100, 900.)],
        ["20240102", "20240103", "20240104", "20240105", "20240108",
         "20240109", "20240110", "20240111", "20240112", "20240115"],
        [10.2, 10.1, 9.9, 10.0, 10.3, 10.1, 9.8, 9.5, 9.6, 9.0],
        lambda i: 10.0 if i < 6 else 10.0 * 10.0 / 10.5,
    )

def test_ret_from_entry_matches_engine_entry_path(tmp_path):
    sym = "920826.BJ"
    class BuyHoldDiv(Strategy):
        def on_start(self, provider, first_date, end_date=None): self._done = False
        def calc_conditions(self, symbol, entry_price, bar, holding_days): return []
        def select(self, bars, snapshot, provider):
            if self._done:
                return {"buy": [], "sell": []}
            if not snapshot.holdings:
                return {"buy": [sym], "sell": []}
            if snapshot.holdings[sym].holding_days >= 9:
                self._done = True
                return {"buy": [], "sell": [sym]}
            return {"buy": [], "sell": []}
    db = str(tmp_path / "r.db")
    Engine(BuyHoldDiv({"initial_capital": 1_000_000}),
           DataProvider(MockDataBackend()), db_path=db, debug=True).run("20240603", "20240624")
    pairs, spec = extract_trade_pairs(db), make_spec()
    panel = dataset.build_panel(MockDataBackend(), [sym], "20240603", "20240624",
                                spec, load_library(), benchmark="000300.SH")
    samples = build_guard_samples(panel, pairs, spec, lookahead=0)
    assert len(pairs) == 1 and len(samples) >= 8
    entry = {d: h["entry_price"]
             for d, js in _query(db, "SELECT date, snapshot_json FROM debug_snapshots")
             if (h := json.loads(js)["holdings_detail"].get(sym))}
    bars = panel.loc[(slice(None), sym), :].droplevel("symbol")
    for row in samples.itertuples():
        exp = bars.loc[row.trade_date, "close"] / entry[row.trade_date] - 1
        assert row.ret_from_entry == pytest.approx(exp, abs=1e-9), row.trade_date

class TestReplayEdgeParity:
    def test_suspended_ex_date_no_rescale(self, tmp_path):
        db = _db(tmp_path, [("20240102", "X", "BUY", "MANUAL", 10, 100, -1000.),
                            ("20240104", "X", "DIV", "CORPORATE", 0, 0, 40.),
                            ("20240112", "X", "SELL", "MANUAL", 10, 100, 999.4)])
        pairs = extract_trade_pairs(db)
        dates = ["20240102", "20240103", "20240108", "20240109", "20240112"]
        panel = _sym_panel(dates, [10.1, 10.0, 9.5, 9.6, 9.4], [10.0, 10.0, 9.5, 9.5, 9.5])
        s = build_guard_samples(panel, pairs, make_spec(), lookahead=0)
        by_d = dict(zip(s["trade_date"], s["ret_from_entry"]))
        assert len(pairs) == 1 and set(by_d) == set(dates) - {"20240112"}
        for d, ret in by_d.items():
            assert ret == pytest.approx(panel.loc[(d, "X"), "close"] / 10.0 - 1), d

    def test_same_day_exit_then_reentry_two_rounds(self, tmp_path):
        db = _db(tmp_path, [("20240102", "X", "BUY", "MANUAL", 10, 100, -1000.),
                            ("20240105", "X", "SELL", "STOP_LOSS", 9.5, 100, 949.9),
                            ("20240105", "X", "BUY", "LIMIT_BUY", 9.5, 100, -950.),
                            ("20240112", "X", "SELL", "TAKE_PROFIT", 10.5, 100, 1049.9)])
        pairs = extract_trade_pairs(db)
        r = pairs[pairs["symbol"] == "X"].sort_values("buy_date")
        assert len(pairs) == 2 and list(r["buy_date"]) == ["20240102", "20240105"]
        assert r.iloc[0]["buy_price"] == pytest.approx(10.0)
        assert r.iloc[1]["buy_price"] == pytest.approx(9.5)
        assert r.iloc[0]["pnl"] == pytest.approx(-50.1)
        assert r.iloc[1]["pnl"] == pytest.approx(99.9)
        assert list(r["trigger"]) == ["STOP_LOSS", "TAKE_PROFIT"]
