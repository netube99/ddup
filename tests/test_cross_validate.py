"""cross_validate 测试 — 自定义 trigger 降级 / 键名对齐 / 成本口径。"""

import json
import subprocess
import sys

import pytest

from btcore import database
from research.cross_validate import (
    _expected_triggers,
    _min_commission_overhead,
    _summarize_sell_triggers,
    load_backtest,
    validate_trades,
)
from tests.test_stats import make_trades

_RUN_SQL = ("INSERT INTO runs (run_id,created_at,strategy,start_date,end_date,initial_capital,"
            "config_json,status,stats_json) VALUES (1,'2026',?,'20240603','20240607',?,?,?,?)")
_TR_SQL = ("INSERT INTO trade_log (run_id,date,symbol,side,trigger,price,shares,turnover,"
           "commission,stamp_tax,transfer_fee,slippage_amount,net_amount,reason)"
           " VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?,?)")
_DAILY_SQL = ("INSERT INTO account_daily (run_id,date,cash,total_value,daily_pnl,"
              "cumulative_pnl,initial_capital,n_holdings) VALUES (1,?,?,?,?,?,?,1)")


def _tr(d, side, trig, px, sh, to, comm, tax=0.0, net=0.0, sym="000001.SZ", rsn=""):
    return [d, sym, side, trig, px, sh, to, comm, tax, 0.0, 0.0, net, rsn]


def _cli(db):
    return subprocess.run(
        [sys.executable, "scripts/cross_validate.py", str(db)], capture_output=True, text=True)


def make_db(tmp_path, name="cv.duckdb", stats=None, extra=()):
    db = tmp_path / name
    rows = [_tr("20240603", "BUY", "MANUAL", 10.0, 10000, 100000.0, 5.0, net=-100005.0),
            _tr("20240605", "SELL", "MANUAL", 11.0, 10000, 110000.0, 5.0, 55.0, 109940.0), *extra]
    with database.init_backtest_db(str(db)) as c:
        c.execute(_RUN_SQL, ["demo", 100000, json.dumps({"initial_capital": 100000}),
                             "completed", json.dumps(stats or {})])
        c.executemany(_TR_SQL, rows)
        c.execute(_DAILY_SQL, ["20240603", 90000, 100000, 0, 0, 100000])
    return db


def make_ledger_db(tmp_path, cap=40000.0):
    db = tmp_path / "ledger.duckdb"
    with database.init_backtest_db(str(db)) as c:
        c.execute("CREATE TABLE ledger_meta (key VARCHAR PRIMARY KEY, value VARCHAR NOT NULL);"
                  "INSERT INTO ledger_meta VALUES ('start_date','20240603'), ('initial_capital',?)",
                  [repr(float(cap))])
        c.execute(_RUN_SQL, ["live", cap, json.dumps({"ledger": str(db)}), "live", "{}"])
        c.executemany(_DAILY_SQL, [("20240603", 30000, 40000, 0, 0, cap),
                                   ("20240607", 34000, 44000, 4000, 4000, cap)])
    return db


def test_triggers_corporate_and_commission():
    assert {"MANUAL", "TARGET", "CORPORATE", "STOP_LOSS", "TAKE_PROFIT",
            "TRAILING_TP", "LIMIT_BUY", "BREAKOUT_BUY", "ML_EXIT"} <= _expected_triggers()
    assert _min_commission_overhead(100, 100_000, 5.0) == pytest.approx(0.005)
    assert _min_commission_overhead(100, 100_000, 1.0) == pytest.approx(0.001)
    tc = make_trades([
        _tr("20240603", "BUY", "MANUAL", 10.0, 1000, 10000.0, 5.0, net=-10005.0),
        _tr("20240605", "SELL", "DYNAMIC_STOP", 11.0, 1000, 11000.0, 5.0, 5.5, 10989.5)])
    ic, nc = validate_trades(tc, {"initial_capital": 100000})
    assert not any("UNEXPECTED_TRIGGER" in i for i in ic) and any("非内置触发类型" in n for n in nc)
    t = make_trades([
        _tr("20240603", "BUY", "MANUAL", 13.4, 3000, 40200.0, 6.03, net=-40206.03),
        _tr("20240604", "STK_DIV", "CORPORATE", 0.0, 4200, 0.0, 0.0, rsn="stk_div"),
        _tr("20240604", "DIV", "CORPORATE", 0.0, 0, 0.0, 0.0, net=60.0, rsn="div"),
        _tr("20240605", "SELL", "MANUAL", 7.1, 4200, 29820.0, 5.0, 14.91, 29800.09)])
    issues, notes = validate_trades(t, {"initial_capital": 100000})
    assert not issues and (t["side"] == "BUY").sum() == (t["side"] == "SELL").sum() == 1
    assert any("总成交: 2 笔" in n for n in notes) and any("日均交易: 0.7 笔" in n for n in notes)


def test_main_cli_custom_trigger_and_stats_keys(tmp_path):
    r1 = _cli(make_db(tmp_path, "cv1.duckdb", extra=[
        _tr("20240606", "BUY", "LIMIT_BUY", 9.0, 3000, 27000.0, 5.0, net=-27005.0),
        _tr("20240607", "SELL", "DYNAMIC_STOP", 9.5, 3000, 28500.0, 5.0, 14.25, 28480.75)]))
    assert r1.returncode == 0 and "非内置触发类型" in r1.stdout
    stats = {"total_return": 0.1, "annualized_return": 0.2, "max_drawdown": -0.05,
             "sharpe": 1.5, "calmar": 2.0, "win_rate": 0.55,
             "round_trip": {"summary": {"avg_holding_days": 3.5}}}
    out = _cli(make_db(tmp_path, "cv2.duckdb", stats=stats)).stdout
    assert all(s in out for s in ("年化收益率: 0.2000", "夏普比率: 1.5000", "平均持有天数: 3.50"))


def test_summarize_sell_triggers():
    t = make_trades([
        _tr("20240603", "BUY", "MANUAL", 10.0, 1000, 10000.0, 5.0, net=-10005.0),
        _tr("20240605", "SELL", "STOP_LOSS", 9.0, 500, 4500.0, 5.0, 2.25, 4492.75),
        _tr("20240606", "SELL", "MANUAL", 11.0, 500, 5500.0, 5.0, 2.75, 5492.25)])
    stats = {"round_trip": {"trip_detail": [{"sell_trigger": "STOP_LOSS", "pnl": -600.0},
                                            {"sell_trigger": "MANUAL", "pnl": 750.0}],
                            "summary": {"total_realized_pnl": 150.0}}}
    df, note = _summarize_sell_triggers(t, stats)
    assert df is not None and {"count", "total_pnl", "avg_pnl", "win_rate"} <= set(df.columns)
    assert "已实现" in note and df["total_pnl"].sum() == pytest.approx(150.0)
    assert (df.loc["STOP_LOSS", "win_rate"], df.loc["MANUAL", "win_rate"]) == (0.0, 1.0)
    df2, note2 = _summarize_sell_triggers(t.iloc[[2]], None)
    assert "net_proceeds" in df2.columns and "total_pnl" not in df2.columns and "净额" in note2


def test_ledger_and_small_buy_zero_commission(tmp_path):
    db = make_ledger_db(tmp_path)
    assert load_backtest(str(db))[3]["initial_capital"] == pytest.approx(40000.0)
    r = _cli(db)
    assert r.returncode == 0 and "(10.00%)" in r.stdout and "-95.60%" not in r.stdout
    t = make_trades([
        _tr("20240603", "BUY", "MANUAL", 10.0, 1000, 100000.0, 5.0, net=-100005.0),
        _tr("20240604", "BUY", "MANUAL", 20.0, 500, 100000.0, 5.0, net=-100005.0, sym="000002.SZ")])
    cfg = {"initial_capital": 200000, "commission_rate": 0.0, "min_commission": 5.0}
    issues, notes = validate_trades(t, cfg)
    assert any("小单买入: 2/2 (100.0%)" in n for n in notes)
    assert any("TOO_MANY_SMALL_TRADES" in i for i in issues)
    issues0, notes0 = validate_trades(t, {**cfg, "min_commission": 0.0})
    assert not any("小单买入" in n for n in notes0)
    assert not any("TOO_MANY_SMALL_TRADES" in i for i in issues0)
