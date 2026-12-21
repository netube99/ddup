"""Brinson 归因测试 — 合成数据单测 + 真库冒烟。"""

import os
import subprocess
import sys

import duckdb
import numpy as np
import pandas as pd
import pytest

from btcore import database
from research.attribution import (
    _aggregate_period,
    _compute_brinson_daily,
    _load_calendar_dates,
    _reconstruct_daily_holdings,
    brinson_attribute,
    brinson_attribute_from_files,
)

DATES = ["20240603", "20240604", "20240605", "20240606", "20240607"]
DIDX = pd.Index(DATES, name="date")
IMAP = {"600036.SH": "银行", "600519.SH": "食品饮料"}
SW = pd.DataFrame({"银行": 0.03, "食品饮料": 0.01}, index=DIDX)
BW = pd.DataFrame({"银行": 0.30, "食品饮料": 0.20}, index=DIDX)
EFF_KEYS = ("allocation_effect", "selection_effect", "interaction_effect", "unexplained")
IND_KEYS = ("portfolio_return", "benchmark_return", "allocation_effect",
            "selection_effect", "interaction_effect")


def _tl(*rows):
    return pd.DataFrame(rows, columns=("id", "date", "symbol", "side", "shares"))


def _bdf(rows):
    return pd.DataFrame(rows, columns=("trade_date", "symbol", "close", "pct_chg")).set_index(
        ["trade_date", "symbol"]).sort_index()


def _bars(dates=DATES):
    return _bdf([(d, s, p * (1 + 0.02 * i), pc) for i, d in enumerate(dates)
                 for s, p, pc in (("600036.SH", 35.0, 2.0), ("600519.SH", 1600.0, 5.0))])


def _df(data, idx=DATES):
    return pd.DataFrame(data, index=idx)


def _agg(h, bw=BW, sw=SW):
    return _aggregate_period(_compute_brinson_daily(h, bw, sw), h, bw, sw)


def _bt_db(path, trades=()):
    with database.init_backtest_db(str(path)) as conn:
        database.write_run(conn, created_at="x", strategy="t", start_date="20240603",
                           end_date="20240701", initial_capital=1e6, config_json="{}",
                           status="completed")
        if trades:
            conn.executemany(
                "INSERT INTO trade_log (id,run_id,date,symbol,side,trigger,price,shares,"
                "turnover,commission) VALUES (?,1,?,?,?,'MANUAL',0.0,?,0.0,0.0)", trades)
    return str(path)


def _parquets(out_dir, ind=None, sw=None, bw=None, bars=None):
    out_dir.mkdir(exist_ok=True)
    p = {k: str(out_dir / f"{k}.parquet")
         for k in ("industry_map", "sw_returns", "benchmark_weights", "bars")}
    (ind if ind is not None else pd.DataFrame(
        {"ts_code": ["600036.SH"], "l1_name": ["银行"]})).to_parquet(p["industry_map"], index=False)
    for k, v, d in (("sw_returns", sw, _df({"银行": [0.01]}, ["20240603"])),
                    ("benchmark_weights", bw, pd.DataFrame()),
                    ("bars", bars, _bdf([("20240603", "600036.SH", 35.0, 1.0)]))):
        (v if v is not None else d).to_parquet(p[k])
    return p


def _from_files(db, p, **kw):
    return brinson_attribute_from_files(
        db, p["industry_map"], p["sw_returns"], p["benchmark_weights"], p["bars"], **kw)


def _ax_inputs():
    return (_tl((1, "20240603", "S.SH", "BUY", 100)),
            _bdf([("20240603", "S.SH", 10.0, 0.0), ("20240605", "S.SH", 10.2, 2.0)]),
            {"S.SH": "银行"})


@pytest.mark.parametrize("rows,day,eret,ew,check_len", [
    ([(1, "20240603", "600036.SH", "BUY", 10000)], "20240604", 0.02, 1.0, True),
    ([(1, "20240603", "600036.SH", "BUY", 100), (2, "20240604", "600036.SH", "STK_DIV", 150),
      (3, "20240605", "600036.SH", "SELL", 150)], "20240605", 0.0, None, False),
    ([(3, "20240603", "600036.SH", "BUY", 100), (4, "20240604", "600036.SH", "SELL", 150),
      (5, "20240604", "600036.SH", "STK_DIV", 150)], "20240604", 0.0, None, False),
    ([(1, "20240603", "600036.SH", "BUY", 100), (2, "20240603", "600519.SH", "BUY", 2),
      (3, "20240604", "600036.SH", "BUY", 50), (4, "20240604", "600036.SH", "STK_DIV", 150)],
     "20240604", None, (200 * 35.7) / (200 * 35.7 + 2 * 1632.0), False),
], ids=["single_buy", "stk_div_then_sell", "sell_same_day_stk_div", "mixed_stk_div"])
def test_reconstruct_holdings_cases(rows, day, eret, ew, check_len):
    df = _reconstruct_daily_holdings(_tl(*rows), _bars(), IMAP)
    assert eret is None or df.loc[day, "portfolio_return"] == pytest.approx(eret)
    w = df.loc[day, "银行_weight"]
    assert pd.isna(w) if ew is None else w == pytest.approx(ew)
    if check_len:
        assert len(df) == len(DATES)
    elif rows[0][0] == 1 and rows[1][3] == "STK_DIV":
        assert df.loc["20240604", "银行_weight"] == pytest.approx(1.0)


def test_reconstruct_multi_trade_and_calendar(tmp_path):
    tl = _tl((1, "20240603", "600036.SH", "BUY", 10000),
             (2, "20240603", "600519.SH", "BUY", 2000), (3, "20240604", "600036.SH", "BUY", 5000),
             (4, "20240605", "600036.SH", "SELL", 5000), (5, "20240606", "600519.SH", "SELL", 1000))
    assert not (r := _reconstruct_daily_holdings(tl, _bars(), IMAP)).empty and "银行_weight" in r
    with duckdb.connect(str(tmp_path / "cal.duckdb")) as c:
        c.execute("CREATE TABLE trade_cal (exchange VARCHAR, cal_date VARCHAR, is_open INT)")
        c.executemany("INSERT INTO trade_cal VALUES (?,?,?)", [
            ("SSE", "20240603", 1), ("SSE", "20240604", 0), ("SSE", "20240605", 1),
            ("SZSE", "20240606", 1), ("SSE", "20240701", 1)])
        assert _load_calendar_dates(c, "20240601", "20240607") == ["20240603", "20240605"]
    with duckdb.connect(":memory:") as c:
        assert _load_calendar_dates(c, "20240601", "20240607") == []


def test_brinson_daily_and_aggregate():
    assert len(_compute_brinson_daily(
        _df({"银行_weight": 0.3, "银行_return": 0.03, "食品饮料_weight": 0.2,
             "食品饮料_return": 0.01, "portfolio_return": 0.03}),
        _df({"银行": 0.3, "食品饮料": 0.2}, [DATES[0], DATES[-1]]), SW)) == len(DATES)
    assert _compute_brinson_daily(
        _df({"银行_weight": 1.0, "银行_return": 0.03, "portfolio_return": 0.03}),
        _df({"银行": 0.3, "医药": 0.7}), SW)["benchmark_return"].iloc[0] == pytest.approx(0.009)
    nan = float("nan")
    hn = pd.DataFrame([(d, 1.0, 0.03, nan, nan, 0.03) if i == 0 else (d, nan, nan, 1.0, 0.01, 0.01)
                       for i, d in enumerate(DATES)],
                      columns=("date", "银行_weight", "银行_return", "食品饮料_weight",
                               "食品饮料_return", "portfolio_return")).set_index("date")
    dn, cols = _compute_brinson_daily(hn, BW, SW), ["allocation", "selection",
                                                    "interaction", "unexplained"]
    assert not dn.empty and all(np.isfinite(dn[c]).all() for c in cols)
    assert np.allclose(dn["excess_return"], dn[cols].sum(axis=1))
    assert _compute_brinson_daily(_df({
        "银行_weight": 1.0, "银行_return": 0.03, "食品饮料_weight": 0.0,
        "食品饮料_return": 0.01, "portfolio_return": 0.03}), BW, SW)["allocation"].sum() > 0
    ds = _compute_brinson_daily(_df({
        "银行_weight": 0.30, "银行_return": 0.05, "食品饮料_weight": 0.20,
        "食品饮料_return": 0.03, "portfolio_return": 0.021}), BW, SW)
    assert abs(ds["allocation"].sum()) < 0.01 and ds["selection"].sum() > 0
    rn = _agg(hn)
    assert all(np.isfinite(rn["summary"][k]) for k in EFF_KEYS)
    assert rn["summary"]["total_excess_return"] == pytest.approx(
        sum(rn["summary"][k] for k in EFF_KEYS))
    assert all(np.isfinite(ind[k]) for ind in rn["industry_detail"].values() for k in IND_KEYS)
    rs = _aggregate_period(
        _df({"portfolio_return": 0.012, "benchmark_return": 0.010, "excess_return": 0.002,
             "allocation": 0.001, "selection": 0.0005, "interaction": 0.0005, "unexplained": 0.0}),
        _df({"银行_weight": 0.50, "银行_return": 0.01, "食品饮料_weight": 0.20,
             "食品饮料_return": 0.03}), BW, SW)
    assert {"summary", "industry_detail", "daily", "exposure_summary"} <= rs.keys()
    assert {"total_portfolio_return", *EFF_KEYS} <= rs["summary"].keys()
    assert abs(rs["industry_detail"]["银行"]["active_weight"] - 0.20) < 0.01
    assert rs["exposure_summary"]["max_single_industry_name"] == "银行"


def test_benchmark_errors_and_dump_exit_nonzero(tmp_path):
    bt, mkt, out = _bt_db(tmp_path / "bt.duckdb"), str(tmp_path / "m.duckdb"), tmp_path / "o"
    with duckdb.connect(mkt) as c:
        c.execute(
            "CREATE TABLE index_member_all (ts_code VARCHAR, l1_name VARCHAR, l1_code VARCHAR);"
            "INSERT INTO index_member_all VALUES ('600036.SH','银行','801780.SI');"
            "CREATE TABLE sw_daily (trade_date VARCHAR, ts_code VARCHAR, name VARCHAR,"
            " pct_change DOUBLE); INSERT INTO sw_daily VALUES ('20240603','801780.SI','银行',1.0);"
            "CREATE TABLE index_weight (index_code VARCHAR, con_code VARCHAR,"
            " trade_date VARCHAR, weight DOUBLE)")
    for res, code in (
        (brinson_attribute(bt, mkt, "20240603", "20240607", index_code="999999.XX"), "999999.XX"),
        (_from_files(bt, _parquets(tmp_path / "pq"), run_id=1, benchmark_code="000300.SH"),
         "000300.SH"),
    ):
        assert "benchmark_weights 无数据" in res["error"] and code in res["error"]
        assert res["summary"] == {}
    proc = subprocess.run([sys.executable, "scripts/dump_brinson_data.py", mkt,
                           "--out", str(out), "--index", "999999.XX"],
                          capture_output=True, text=True)
    assert proc.returncode != 0 and "999999.XX" in proc.stderr
    assert not (out / "benchmark_weights.parquet").exists()


@pytest.mark.real_db
def test_real_db_full_attribution_pipeline(tmp_path):
    db = _bt_db(tmp_path / "bt.duckdb", [
        (1, "20240603", "600036.SH", "BUY", 50000), (2, "20240603", "601398.SH", "BUY", 100000),
        (3, "20240603", "600519.SH", "BUY", 100)])
    try:
        from adapters.tushare import _DEFAULT_DB_PATH
    except ImportError:
        pytest.skip("adapters/tushare.py 未配置")
    if not _DEFAULT_DB_PATH or not os.path.exists(_DEFAULT_DB_PATH):
        pytest.skip("真实 tushare 数据库不可用")
    res = brinson_attribute(db, _DEFAULT_DB_PATH, "20240601", "20240701")
    assert "summary" in res and len(res["daily"]) > 0
    assert res["industry_detail"]["银行"]["avg_portfolio_weight"] > 0.5


def test_from_files_pipeline_and_errors(tmp_path):
    db = _bt_db(tmp_path / "bt.duckdb", [
        (1, "20240603", "600036.SH", "BUY", 10000), (2, "20240603", "600519.SH", "BUY", 2000),
        (3, "20240604", "600036.SH", "BUY", 5000), (4, "20240605", "600036.SH", "SELL", 5000),
        (5, "20240606", "600519.SH", "SELL", 1000)])
    idx = pd.Index(DATES, name="trade_date")
    p = _parquets(tmp_path / "pq", ind=pd.DataFrame(IMAP.items(), columns=("ts_code", "l1_name")),
                  sw=_df({"银行": 3.0, "食品饮料": 1.0}, idx),
                  bw=_df({"银行": 0.30, "食品饮料": 0.20}, idx), bars=_bars())
    res = _from_files(db, p, run_id=1)
    assert "error" not in res and "银行" in res["industry_detail"]
    assert {"summary", "industry_detail", "daily", "exposure_summary"} <= res.keys()
    assert {"total_portfolio_return", *EFF_KEYS} <= (s := res["summary"]).keys()
    assert abs(s["total_excess_return"] - sum(s[k] for k in EFF_KEYS)) < 1e-8
    missing = str(tmp_path / "nonexistent.parquet")
    with pytest.raises(FileNotFoundError, match="industry_map"):
        brinson_attribute_from_files(db, missing, missing, missing, missing)
    p0 = _parquets(tmp_path / "pq0", ind=pd.DataFrame({"ts_code": [], "l1_name": []}),
                   sw=pd.DataFrame(), bw=pd.DataFrame(), bars=pd.DataFrame())
    assert _from_files(db, p0)["error"] == "sw_returns 为空"
    db2 = _bt_db(tmp_path / "t2.duckdb", [(1, "20240603", "600036.SH", "BUY", 10000)])
    p2 = _parquets(tmp_path / "pq2", sw=_df({"银行": [0.01]}, ["20240605"]),
                   bw=_df({"银行": [1.0]}, ["20240605"]),
                   bars=_bdf([("20240605", "600036.SH", 35.0, 1.0)]))
    assert "bars 起点" in (err := _from_files(db2, p2, run_id=1)["error"]) and "20240603" in err


def test_benchmark_only_and_period_average():
    d3, d4 = DATES[:3], DATES[:4]
    r1 = _agg(_df({"X_weight": 1.0, "X_return": 0.01, "portfolio_return": 0.01},
                  pd.Index(d3, name="date")),
              _df({"X": 0.6, "Y": 0.4}, d3), _df({"X": 0.01, "Y": 0.02}, d3))
    y, sm = r1["industry_detail"]["Y"], r1["summary"]
    assert y["allocation_effect"] == pytest.approx(-0.0072) and y["avg_portfolio_weight"] == 0.0
    assert sum(d["total_contribution"] for d in r1["industry_detail"].values()) == (
        pytest.approx(sum(sm[k] for k in EFF_KEYS[:3]), abs=1e-6))
    h2 = pd.DataFrame(
        [{"date": d, "X_weight": 1.0, "X_return": 0.01, "portfolio_return": 0.01} for d in d4[:2]]
        + [{"date": d, "Y_weight": 1.0, "Y_return": 0.02, "portfolio_return": 0.02} for d in d4[2:]]
    ).set_index("date")
    r2 = _agg(h2, _df({"X": 0.5, "Y": 0.5}, d4), _df({"X": 0.01, "Y": 0.02}, d4))
    exp, x = r2["exposure_summary"], r2["industry_detail"]["X"]
    assert exp["max_single_industry_weight"] == pytest.approx(0.5)
    assert exp["effective_n_industries"] == pytest.approx(2.0, abs=0.01)
    assert exp["max_single_industry_name"] in ("X", "Y")
    assert x["avg_portfolio_weight"] == pytest.approx(0.5) and x["active_weight"] == 0.0


@pytest.mark.parametrize("cal,expected_idx", [
    (DATES[:3], DATES[:3]),
    (["20240601", "20240602", *DATES[:3], "20240606"], DATES[:3]),
    (None, ["20240603", "20240605"]),
], ids=["suspension_in_axis", "outside_bars_ignored", "no_calendar_fallback"])
def test_calendar_axis_dates(cal, expected_idx):
    df = _reconstruct_daily_holdings(*_ax_inputs(), calendar_dates=cal)
    assert list(df.index) == expected_idx
    if "20240604" in expected_idx:
        assert df.loc["20240604", "portfolio_return"] == 0.0


def test_benchmark_accrues_over_suspension_day():
    h = _reconstruct_daily_holdings(*_ax_inputs(), calendar_dates=DATES[:3])
    d = _compute_brinson_daily(h, _df({"银行": 1.0}, DATES[:3]), _df({"银行": 0.01}, DATES[:3]))
    assert list(d.index) == DATES[:3] and d["benchmark_return"].sum() == pytest.approx(0.03)
    assert d.loc["20240604", "portfolio_return"] == 0.0
