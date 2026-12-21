"""debug_snapshots tests: write/overwrite, Engine debug flag, replay CLI, decision-site bars."""
import json
import subprocess
import sys
from contextlib import closing

from btcore.database import init_backtest_db, write_debug_snapshot
from btcore.engine import Engine
from btcore.provider import DataProvider
from btcore.strategy import Strategy
from tests.conftest import MockDataBackend
from tests.test_invariants.conftest import AccumulateBuyStrategy


def _fetch(conn):
    row = conn.execute(
        "SELECT snapshot_json FROM debug_snapshots WHERE run_id=1 ORDER BY date").fetchone()
    return None if row is None else json.loads(row[0])


def _step_engine(debug: bool):
    prov = DataProvider(MockDataBackend())
    bars_df, cal = prov.get_engine_bars(None, "20240701").sort_index(), prov.get_calendar(
        "20240603", "20240607")
    strat = AccumulateBuyStrategy({"slippage_ticks": 0, "max_positions": 2})
    eng = Engine(strat, prov, initial_capital=1e6, db_path=":memory:", max_positions=2, debug=debug)
    eng.bars_df = bars_df
    eng.bars_by_date = {d: g.droplevel("trade_date")
                        for d, g in bars_df.groupby(level="trade_date", sort=False)}
    strat.on_start(prov, cal[0])
    conn = init_backtest_db(":memory:")
    eng.run_id = 1
    eng.compute_pending(cal[0])
    for today in cal:
        if today in eng.bars_by_date:
            eng.step(today, eng.bars_by_date[today], conn)
    return conn


class TestWriteDebugSnapshot:
    def test_writes_valid_json(self, tmp_path):
        with closing(init_backtest_db(str(tmp_path / "test.db"))) as conn:
            write_debug_snapshot(conn, 1, "20240603", {
                "date": "20240603", "account": {"cash": 9e5, "total_value": 1e6, "n_holdings": 2},
                "pending": {"buy": ["000001.SZ"], "sell": [], "buy_conditions": []},
                "holdings_detail": {"600036.SH": {"shares": 10000, "entry_price": 35.0,
                                                  "entry_date": "20240601", "holding_days": 2}},
                "bars_subset": {"600036.SH": {"close": 36.0}},
            })
            conn.commit()
            s = _fetch(conn)
        assert s["date"] == "20240603" and s["account"]["n_holdings"] == 2
        assert s["holdings_detail"]["600036.SH"]["shares"] == 10000

    def test_insert_or_replace(self, tmp_path):
        with closing(init_backtest_db(str(tmp_path / "test.db"))) as conn:
            write_debug_snapshot(conn, 1, "20240603", {"date": "20240603", "v": 1})
            write_debug_snapshot(conn, 1, "20240603", {"date": "20240603", "v": 2})
            conn.commit()
            assert _fetch(conn)["v"] == 2


class TestEngineDebugMode:
    def _cnt(self, debug: bool) -> int:
        with closing(_step_engine(debug)) as conn:
            return conn.execute("SELECT COUNT(*) FROM debug_snapshots WHERE run_id=1").fetchone()[0]

    def test_debug_writes_snapshots(self): assert self._cnt(True) > 0
    def test_non_debug_no_snapshots(self): assert self._cnt(False) == 0

    def test_snapshot_json_has_expected_keys(self):
        with closing(_step_engine(True)) as conn:
            snap = _fetch(conn)
        assert snap is not None and {"cash", "total_value"} <= set(snap["account"])
        assert {"date", "account", "pending", "holdings_detail", "bars_subset"} <= set(snap)


class TestReplayDefaultRun:
    @staticmethod
    def _run(db, start, end):
        class _Idle(Strategy):
            REQUIRED_FIELDS = ["open", "high", "low", "close", "vol", "adj_factor"]
            def select(self, bars, snap, p): return {"buy": [], "sell": []}
        Engine(_Idle(config={"max_positions": 5, "initial_capital": 1e5}),
               DataProvider(MockDataBackend()), db_path=db, initial_capital=1e5,
               debug=True).run(start, end)

    @staticmethod
    def _cli(db, *extra):
        return subprocess.run([sys.executable, "scripts/replay.py", db, *extra, "--list-symbols"],
                              capture_output=True, text=True)

    def test_default_uses_latest_run(self, tmp_path):
        db = str(tmp_path / "replay.db")
        self._run(db, "20240603", "20240605")
        self._run(db, "20240606", "20240607")
        r, r1 = self._cli(db), self._cli(db, "--run-id", "1")
        assert r.returncode == 0 and "20240606" in r.stdout and "20240603" not in r.stdout
        assert "20240603" in r1.stdout and "20240606" not in r1.stdout

    def test_nonexistent_run_id_reports_missing(self, tmp_path):
        db = str(tmp_path / "replay.db")
        self._run(db, "20240603", "20240605")
        r = self._cli(db, "--run-id", "99")
        assert r.returncode == 1 and "run 99 不存在" in r.stderr


def test_holding_model_columns_in_snapshot():
    eng = Engine(AccumulateBuyStrategy({"slippage_ticks": 0, "max_positions": 2}),
                 DataProvider(MockDataBackend()), initial_capital=1e6, db_path=":memory:",
                 debug=True)
    eng.run_id = 1
    bar = {"trade_date": "20240603", "open": 10.0, "close": 10.5,
           "ml_holding_model": 0.73, "_private_cache": 1}
    with closing(init_backtest_db(":memory:")) as conn:
        eng._write_debug_snapshot(
            conn, "20240603", {"buy": ["000001.SZ"], "sell": [], "buy_conditions": []},
            {"000001.SZ": bar, "000002.SZ": {"trade_date": "20240603", "open": 20.0}})
        conn.commit()
        sub = _fetch(conn)["bars_subset"]
    assert "000001.SZ" in sub and "000002.SZ" not in sub
    assert sub["000001.SZ"]["ml_holding_model"] == 0.73 and "_private_cache" not in sub["000001.SZ"]
