"""TDD 审查回归 — DuckDB 迁移（研究层，F-RPT）。"""

import json
import sqlite3

import duckdb
import pandas as pd
import pytest

from btcore import database
from research import attribution, report
from research.cross_validate import load_backtest
from research.replay import run_replay


def _sqlite(path, ddl="CREATE TABLE runs (run_id INTEGER)") -> str:
    with sqlite3.connect(str(path)) as c:
        c.execute(ddl)
    return str(path)


def _seed_result(path) -> str:
    with database.init_backtest_db(str(path)) as c:
        database.write_run(c, created_at="2026", strategy="demo", start_date="20240603",
                           end_date="20240607", initial_capital=100000,
                           config_json=json.dumps({"initial_capital": 100000}), status="completed")
        c.execute("INSERT INTO account_daily (run_id,date,cash,total_value,daily_pnl,"
                  "initial_capital,n_holdings) VALUES (1,'20240603',90000,100000,0,100000,1);"
                  "INSERT INTO trade_log (run_id,date,symbol,side,trigger,price,shares,turnover,"
                  "commission,stamp_tax,transfer_fee,slippage_amount,net_amount,reason)"
                  " VALUES (1,'20240603','000001.SZ','BUY','MANUAL',10,10000,100000,5,0,0,0,"
                  "-100005,''); INSERT INTO holdings (symbol,entry_date,entry_price,shares,cost)"
                  " VALUES ('000001.SZ','20240603',10.0,10000,100000.0)")
    return str(path)


def _market(path) -> str:
    ds = ("20240603", "20240604", "20240605", "20240606", "20240607")
    with duckdb.connect(str(path)) as c:
        c.execute("CREATE TABLE index_member_all (ts_code VARCHAR, l1_name VARCHAR,"
                  " l1_code VARCHAR); INSERT INTO index_member_all VALUES"
                  " ('600036.SH','银行','801780.SI'),('600519.SH','食品饮料','801010.SI'),"
                  " ('000001.SZ','银行','801780.SI');"
                  " CREATE TABLE sw_daily (trade_date VARCHAR, ts_code VARCHAR, name VARCHAR,"
                  " pct_change DOUBLE); CREATE TABLE index_weight (index_code VARCHAR,"
                  " con_code VARCHAR, trade_date VARCHAR, weight DOUBLE);"
                  " CREATE TABLE stk_factor_pro (ts_code VARCHAR, trade_date VARCHAR,"
                  " close DOUBLE, pct_chg DOUBLE)")
        c.executemany("INSERT INTO sw_daily VALUES (?,?,?,?)", [
            (d, code, nm, pc) for d in ds
            for code, nm, pc in (("801780.SI", "银行", 1.0), ("801010.SI", "食品饮料", 2.0))])
        c.executemany("INSERT INTO stk_factor_pro VALUES (?,?,?,?)", [
            (s, d, p * (1 + 0.02 * i), pc) for i, d in enumerate(ds)
            for s, p, pc in (("600036.SH", 35.0, 2.0), ("600519.SH", 1600.0, 5.0),
                             ("000001.SZ", 10.0, 2.0))])
        c.executemany("INSERT INTO index_weight VALUES ('000300.SH',?,?,?)", [
            (s, d, w) for d in ("20240603", "20240607")
            for s, w in (("600036.SH", 30.0), ("600519.SH", 20.0))])
    return str(path)


def test_sqlite_rejections_and_missing_provider(tmp_path):
    with pytest.raises(ValueError, match="不是 DuckDB 格式"):
        attribution._open_provider_db(_sqlite(tmp_path / "m.sqlite"))
    with pytest.raises(FileNotFoundError):
        attribution._open_provider_db(str(tmp_path / "no_such.duckdb"))
    duckdb.connect(mkt := str(tmp_path / "m.duckdb")).close()
    res_sq = _sqlite(tmp_path / "r.sqlite", "CREATE TABLE trade_log (id INTEGER)")
    with pytest.raises(ValueError, match="不是 DuckDB 格式"):
        attribution.brinson_attribute(res_sq, mkt, "20240101", "20240131")
    mkt_sq = _sqlite(tmp_path / "m2.sqlite",
                     "CREATE TABLE index_member_all (ts_code TEXT, l1_name TEXT, l1_code TEXT)")
    with pytest.raises(ValueError, match="行情库"):
        attribution.brinson_attribute(_seed_result(tmp_path / "r.duckdb"),
                                      mkt_sq, "20240101", "20240131")
    (out := tmp_path / "data").mkdir()
    pd.DataFrame({"ts_code": ["600036.SH"], "l1_name": ["银行"]}).to_parquet(
        out / "industry_map.parquet", index=False)
    for name, val in (("sw_returns", 0.01), ("benchmark_weights", 0.3)):
        pd.DataFrame({"银行": [val]}, index=["20240603"]).to_parquet(out / f"{name}.parquet")
    pd.DataFrame({"close": [35.0], "pct_chg": [2.0]}, index=pd.MultiIndex.from_tuples(
        [("20240603", "600036.SH")], names=["trade_date", "symbol"])).to_parquet(
        out / "bars.parquet")
    pqs = [str(out / f"{n}.parquet")
           for n in ("industry_map", "sw_returns", "benchmark_weights", "bars")]
    with pytest.raises(ValueError, match="不是 DuckDB 格式"):
        attribution.brinson_attribute_from_files(res_sq, *pqs, run_id=1)


def test_attribution_full_path_and_loaders(tmp_path):
    mkt, res_db = _market(tmp_path / "m.duckdb"), _seed_result(tmp_path / "r.duckdb")
    res = attribution.brinson_attribute(res_db, mkt, "20240603", "20240607")
    assert "error" not in res and res["summary"]["total_benchmark_return"] > 0
    assert "银行" in res["industry_detail"]
    with database.connect_result_db(mkt, read_only=True) as conn:
        imap, codes = attribution._load_industry_map(conn)
        df = attribution._load_bars_for_symbols(conn, ["000001.SZ"], "20240603", "20240604")
    assert imap == {"600036.SH": "银行", "600519.SH": "食品饮料", "000001.SZ": "银行"}
    assert codes == ["801010.SI", "801780.SI"]
    assert list(df.index) == [("20240603", "000001.SZ"), ("20240604", "000001.SZ")]
    assert df["close"].tolist() == pytest.approx([10.0, 10.2])


def test_readonly_coexistence_missing_and_cli_errors(tmp_path, capsys):
    db = _seed_result(tmp_path / "cv.duckdb")
    with database.connect_result_db(db, read_only=True) as chk:
        trades, _, _, cfg, run = load_backtest(db, 1)
        assert len(report.load_runs(db)) == 1
        assert chk.execute("SELECT COUNT(*) FROM holdings").fetchone()[0] == 1
    assert run["run_id"] == 1 and cfg["initial_capital"] == 100000 and len(trades) == 1
    missing = tmp_path / "missing.duckdb"
    for loader in (load_backtest, report.load_runs):
        with pytest.raises(duckdb.Error):
            loader(str(missing))
        assert not missing.exists()
    database.init_backtest_db(empty := str(tmp_path / "empty.duckdb")).close()
    with pytest.raises(ValueError, match="没有可用 run"):
        report.generate_report_from_db(empty, str(tmp_path / "r.html"))
    with pytest.raises(ValueError, match="至少需要 2 个 run"):
        report.generate_compare_report(db, str(tmp_path / "cmp.html"))
    assert run_replay(str(missing)) == 1
    assert "无法打开结果库" in (err := capsys.readouterr().err) and "missing.duckdb" in err
