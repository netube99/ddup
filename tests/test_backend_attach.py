"""连接注入 + 异构上游（SQLite ATTACH / CSV VIEW）接入测试。"""

import sqlite3

import duckdb
import pandas as pd
import pytest

from btcore.generic_sql import GenericSQLBackend

_COLS = ("open", "high", "low", "close", "vol", "pre_close", "up_limit", "down_limit")
SQLITE_FORM = {
    "symbol": "ts_code", "date": "trade_date", **{c: f"src.quotes.{c}" for c in _COLS},
    "adj_factor": "src.adj.adj_factor", "calendar_date": "src.cal.cal_date",
    "dividend_ex_date": "src.div.ex_date", "dividend_stk_div": "src.div.stk_div",
    "dividend_cash_div": "src.div.cash_div",
}
CSV_FORM = {
    "symbol": "ts_code", "date": "trade_date", **{c: f"quotes.{c}" for c in (*_COLS, "adj_factor")},
    "calendar_date": "cal.cal_date", "dividend_ex_date": "div.ex_date",
    "dividend_stk_div": "div.stk_div", "dividend_cash_div": "div.cash_div",
}
DIRTY_CSV = ("code,dt,open,high,low,close,vol,adj_factor,pre_close\n"
             "1,2024-01-02,10.0,10.8,9.9,10.5,1000,1.5,10.0\n"
             "600000,2024-01-02,8.0,8.5,7.8,8.2,2000,1.0,8.0\n")
_EXP_DIV = {"000001.SZ": {"stk_div": 0.0, "cash_div": 0.5}}


def _sqlite_conn(tmp_path):
    db = str(tmp_path / "upstream.db")
    with sqlite3.connect(db) as s:
        s.executescript(
            "CREATE TABLE quotes (ts_code TEXT,trade_date TEXT,open REAL,high REAL,low REAL,"
            "close REAL,vol REAL,pre_close REAL,up_limit REAL,down_limit REAL);"
            "CREATE TABLE adj (ts_code TEXT,trade_date TEXT,adj_factor REAL);"
            "CREATE TABLE cal (cal_date TEXT);"
            "CREATE TABLE div (ts_code TEXT,ex_date TEXT,stk_div REAL,cash_div REAL);"
            "INSERT INTO quotes VALUES ('000001.SZ','20240102',10,10.8,9.9,10.5,1000,10,11,9);"
            "INSERT INTO quotes VALUES ('600000.SH','20240102',8,8.5,7.8,8.2,2000,8,8.8,7.2);"
            "INSERT INTO adj VALUES ('000001.SZ','20240102',1.5),('600000.SH','20240102',1.0);"
            "INSERT INTO cal VALUES ('20240101'),('20240102');"
            "INSERT INTO div VALUES ('000001.SZ','20240103',0.0,0.5);")
    conn = duckdb.connect()
    try:
        conn.execute(f"ATTACH '{db}' AS src (TYPE SQLITE)")
    except duckdb.Error as exc:
        conn.close()
        pytest.skip(f"sqlite_scanner 不可用: {exc}")
    return conn


def _csvs(tmp_path):
    out = {}
    for k, txt in (("q", DIRTY_CSV), ("c", "cal_date\n20240101\n20240102\n"),
                   ("d", "code,ex_date,stk_div,cash_div\n1,20240103,0,0.5\n")):
        (p := tmp_path / f"{k}.csv").write_text(txt, encoding="utf-8")
        out[k] = p
    return out


def test_conn_and_db_path_mutually_exclusive_and_missing(tmp_path):
    with pytest.raises(ValueError, match="二选一"):
        GenericSQLBackend(dict(SQLITE_FORM))
    with duckdb.connect() as c, pytest.raises(ValueError, match="二选一"):
        GenericSQLBackend(dict(SQLITE_FORM), str(tmp_path / "x.duckdb"), conn=c)
    with pytest.raises(FileNotFoundError):
        GenericSQLBackend(SQLITE_FORM, str(tmp_path / "nope.duckdb"))


def test_sqlite_attach_query_prune_and_lifecycle(tmp_path):
    with _sqlite_conn(tmp_path) as conn:
        with GenericSQLBackend(SQLITE_FORM, conn=conn) as b:
            df = b.query_bars(None, "20240101", "20240131")
            assert set(df.index.get_level_values("symbol")) == {"000001.SZ", "600000.SH"}
            row = df.loc[("20240102", "000001.SZ")]
            assert (row["close"], row["adj_factor"]) == (10.5, 1.5)
            assert b.get_calendar("20240101", "20240102") == ["20240101", "20240102"]
            assert b.get_dividends_on_date("20240103") == _EXP_DIV
            pruned = b.query_bars(["000001.SZ"], "20240101", "20240131", columns=["close"])
            assert list(pruned.columns) == ["close"]
            assert set(pruned.index.get_level_values("symbol")) == {"000001.SZ"}
        assert conn.execute("SELECT 42").fetchone() == (42,)


def test_csv_view_cleaning_and_dirty_key_rejection(tmp_path):
    p = _csvs(tmp_path)
    with duckdb.connect() as conn:
        conn.execute(f"""
        CREATE VIEW quotes AS SELECT
            CASE WHEN code < 100000 THEN printf('%06d.SZ', code) ELSE printf('%06d.SH', code)
            END AS ts_code, strftime(dt, '%Y%m%d') AS trade_date, open, high, low, close, vol,
            adj_factor, pre_close, CAST(NULL AS DOUBLE) AS up_limit,
            CAST(NULL AS DOUBLE) AS down_limit FROM read_csv('{p["q"]}', header=true);
        CREATE VIEW cal AS SELECT CAST(cal_date AS VARCHAR) AS cal_date
            FROM read_csv('{p["c"]}', header=true);
        CREATE VIEW div AS SELECT printf('%06d.SZ', code) AS ts_code,
            CAST(ex_date AS VARCHAR) AS ex_date, stk_div, cash_div
            FROM read_csv('{p["d"]}', header=true);
        CREATE VIEW dirty AS SELECT code AS ts_code, dt AS trade_date, * EXCLUDE (code, dt)
            FROM read_csv('{p["q"]}', header=true);
        CREATE VIEW dirty_cal AS SELECT * FROM read_csv('{p["c"]}', header=true);
        CREATE VIEW dirty_div AS SELECT code AS ts_code, ex_date, stk_div, cash_div
            FROM read_csv('{p["d"]}', header=true)""")
        with GenericSQLBackend(CSV_FORM, conn=conn) as b:
            df = b.query_bars(None, "20240101", "20240131")
            assert set(df.index.get_level_values("symbol")) == {"000001.SZ", "600000.SH"}
            assert set(df.index.get_level_values("trade_date")) == {"20240102"}
            row = df.loc[("20240102", "000001.SZ")]
            assert (row["close"], row["adj_factor"]) == (10.5, 1.5) and pd.isna(row["up_limit"])
            assert b.get_dividends_on_date("20240103") == _EXP_DIV
        dirty = {**CSV_FORM, **{c: f"dirty.{c}" for c in (*_COLS[:6], "adj_factor")},
                 "up_limit": "dirty.open", "down_limit": "dirty.open",
                 "calendar_date": "dirty_cal.cal_date", "dividend_ex_date": "dirty_div.ex_date",
                 "dividend_stk_div": "dirty_div.stk_div", "dividend_cash_div": "dirty_div.cash_div"}
        with pytest.raises(ValueError, match="键列类型不匹配"):
            GenericSQLBackend(dirty, conn=conn)
