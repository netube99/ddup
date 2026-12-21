"""GenericSQLBackend 契约测试：全平铺填表式 DuckDB 后端。"""

import logging
import shutil
import sqlite3

import duckdb
import pandas as pd
import pytest

from btcore.generic_sql import GenericSQLBackend

MINIMAL_FORM = {
    "symbol": "ts_code", "date": "trade_date",
    **{c: f"quotes_a.{c}" for c in ("open", "high", "close", "vol", "adj_factor", "pre_close")},
    **{c: f"quotes_b.{c}" for c in ("low", "up_limit", "down_limit")},
    "calendar_date": "cal.cal_date", "dividend_ex_date": "div.ex_date",
    "dividend_stk_div": "div.stk_div", "dividend_cash_div": "div.cash_div",
}
FULL_FORM = {
    **MINIMAL_FORM,
    "extra_fields": {"amount": "quotes_a.amount", "pe_ttm": "quotes_a.pe_ttm",
                     "score": "aux.score", "score2": "aux2.score2"},
    "tables": {"aux2": {"symbol": "code", "date": "dt"}, "cal": {"filter": {"is_open": 1}},
               "div": {"filter": {"note": "实施", "ex_date": None}},
               "st": {"filter": {"type": "ST"}}},
    "st_symbol": "st.ts_code", "industry_name": "ind.name", "listing_date": "listings.list_date",
    "index_code": "idx.index_code", "index_member": "idx.con_code",
    "benchmark_close": "bench.close", "benchmark_adj_factor": "badj.adj_factor",
    "benchmark_code": "510300.SH",
}
_EXTRAS = ("get_benchmark_bars", "get_st_map", "get_stock_industries",
           "get_recent_listings", "get_index_members")
_SEEDS = [
    ("quotes_a", "ts_code VARCHAR, trade_date VARCHAR, open DOUBLE, high DOUBLE, close DOUBLE,"
     " vol DOUBLE, amount DOUBLE, adj_factor DOUBLE, pre_close DOUBLE, pe_ttm DOUBLE",
     [("000001.SZ", "20240102", 10.0, 10.8, 10.5, 100.0, 1050.0, 2.0, 10.0, 8.0),
      ("000001.SZ", "20240103", 10.5, 11.0, 11.0, 110.0, 1210.0, 2.0, 10.5, 8.1),
      ("600000.SH", "20240102", 20.0, 20.6, 20.5, 200.0, 4100.0, 1.5, 20.0, 6.0)]),
    ("quotes_b", "ts_code VARCHAR, trade_date VARCHAR, low DOUBLE, up_limit DOUBLE,"
     " down_limit DOUBLE",
     [("000001.SZ", "20240102", 9.9, 11.0, 9.0), ("000001.SZ", "20240103", 10.4, 11.55, 9.45),
      ("600000.SH", "20240103", 20.1, 22.0, 18.0)]),
    ("aux", "ts_code VARCHAR, trade_date VARCHAR, score DOUBLE", [("000001.SZ", "20240102", 0.9)]),
    ("aux2", "code VARCHAR, dt VARCHAR, score2 DOUBLE", [("000001.SZ", "20240102", 7.7)]),
    ("cal", "cal_date VARCHAR, is_open BIGINT",
     [("20240102", 1), ("20240103", 1), ("20240104", 0)]),
    ("div", "ts_code VARCHAR, ex_date VARCHAR, stk_div DOUBLE, cash_div DOUBLE, note VARCHAR",
     [("000001.SZ", "20240103", 0.5, 1.0, "实施"), ("600000.SH", "20240103", None, 0.3, "实施"),
      ("300750.SZ", "20240103", 0.2, 0.2, "预案"), ("399001.SZ", None, 0.1, 0.1, "实施")]),
    ("st", "ts_code VARCHAR, trade_date VARCHAR, type VARCHAR",
     [("000001.SZ", "20240101", "ST"), ("600000.SH", "20240105", "ST"),
      ("300750.SZ", "20240101", "PT")]),
    ("ind", "ts_code VARCHAR, name VARCHAR", [("000001.SZ", "银行")]),
    ("listings", "ts_code VARCHAR, list_date VARCHAR",
     [("000001.SZ", "20231201"), ("600000.SH", "20240101")]),
    ("idx", "index_code VARCHAR, con_code VARCHAR, trade_date VARCHAR",
     [("000300.SH", "000001.SZ", "20231229"), ("000300.SH", "600000.SH", "20231229"),
      ("000905.SH", "300750.SZ", "20231229")]),
    ("bench", "ts_code VARCHAR, trade_date VARCHAR, close DOUBLE",
     [("510300.SH", "20240102", 10.0), ("510300.SH", "20240103", 11.0),
      ("000905.SH", "20240102", 5.0)]),
    ("badj", "ts_code VARCHAR, trade_date VARCHAR, adj_factor DOUBLE",
     [("510300.SH", "20240102", 2.0), ("510300.SH", "20240103", 2.2)]),
]
_DIV_EXPECTED = {"000001.SZ": {"stk_div": 0.5, "cash_div": 1.0},
                 "600000.SH": {"stk_div": 0.0, "cash_div": 0.3}}


def _exec(path, sql, params=None):
    with duckdb.connect(path) as c:
        c.execute(sql, params or [])


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "test.duckdb")
    with duckdb.connect(path) as c:
        for tbl, ddl, rows in _SEEDS:
            c.execute(f"CREATE TABLE {tbl} ({ddl})")
            c.executemany(f"INSERT INTO {tbl} VALUES ({','.join('?' * len(rows[0]))})", rows)
    return path


@pytest.fixture
def backend(db_path):
    with GenericSQLBackend(FULL_FORM, db_path) as b:
        yield b


def test_invalid_form_rejected(db_path):
    cases = [
        ({k: v for k, v in MINIMAL_FORM.items() if k != "vol"}, "vol"),
        ({**MINIMAL_FORM, "open": "open"}, "表名.字段名"),
        ({**MINIMAL_FORM, "symbol": "quotes_a.ts_code"}, "列名"),
        ({**MINIMAL_FORM, "bar_table": "quotes_a"}, "未知键"),
        ({**MINIMAL_FORM, "st_symbol": "no_such_table.ts_code"}, "不存在"),
        ({**MINIMAL_FORM, "open": "quotes_a.no_such_col"}, r"quotes_a\.no_such_col"),
        ({**MINIMAL_FORM, "index_code": "idx.index_code"}, "成对"),
        ({**MINIMAL_FORM, "benchmark_adj_factor": "badj.adj_factor"}, "benchmark_close"),
        ({**MINIMAL_FORM, "index_code": "idx.index_code", "index_member": "aux.con_code"},
         "同一张表"),
        ({**MINIMAL_FORM, "dividend_cash_div": "aux.cash_div"}, "同一张表"),
        ({**MINIMAL_FORM, "extra_fields": {"pct_chg": "quotes_a.close"}}, "保留名"),
        ({**MINIMAL_FORM, "extra_fields": {"open": "quotes_a.open"}}, "保留名"),
        ({**MINIMAL_FORM, "tables": {"no_such": {"filter": {"a": 1}}}}, "未被任何字段引用"),
        ({**FULL_FORM, "tables": {**FULL_FORM["tables"], "aux2": {"foo": 1}}}, "未知键"),
        ({**MINIMAL_FORM, "tables": {"quotes_a": {"filter": {"a": 1}}}},
         "只对日历/分红/ST/指数成分表有效"),
    ]
    for form, match in cases:
        with pytest.raises(ValueError, match=match):
            GenericSQLBackend(form, db_path)


def test_extras_bench_only_and_override(db_path, backend):
    with GenericSQLBackend(MINIMAL_FORM, db_path) as m:
        assert all(not hasattr(m, k) and getattr(m, k, None) is None for k in _EXTRAS)
    assert all(callable(getattr(backend, k)) for k in _EXTRAS)
    form = {k: v for k, v in FULL_FORM.items() if k != "benchmark_adj_factor"}
    with GenericSQLBackend(form, db_path) as b:
        assert b.get_benchmark_bars("510300.SH", "20240102", "20240103")[
            "hfq_close"].tolist() == [10.0, 11.0]

    class Custom(GenericSQLBackend):
        def get_benchmark_bars(self, code=None, start="", end=""):
            return "custom"

    with Custom(FULL_FORM, db_path) as c:
        assert c.get_benchmark_bars() == "custom"


def test_query_bars_calendar_dividends_and_cache(db_path, backend):
    df = backend.query_bars(["000001.SZ"], "20240102", "20240103")
    assert list(df.index.names) == ["trade_date", "symbol"] and len(df) == 2
    assert {"open", "close", "low", "pe_ttm", "up_limit", "down_limit",
            "score", "score2"} <= set(df.columns)
    r = df.loc[("20240102", "000001.SZ")]
    assert (r["up_limit"], r["low"], r["score"], r["score2"]) == (11.0, 9.9, 0.9, 7.7)
    u = backend.query_bars(["600000.SH"], "20240102", "20240103")
    ra, rb = u.loc[("20240102", "600000.SH")], u.loc[("20240103", "600000.SH")]
    assert ra["close"] == 20.5 and pd.isna(ra["low"]) and pd.isna(ra["up_limit"])
    assert pd.isna(rb["close"]) and pd.isna(rb["open"])
    assert (rb["low"], rb["up_limit"]) == (20.1, 22.0)
    assert sorted(backend.query_bars(["000001.SZ"], "20240102", "20240103",
                                     ["close", "down_limit", "score"]).columns) == [
        "close", "down_limit", "score"]
    with pytest.raises(ValueError, match="未知列名"):
        backend.query_bars(["000001.SZ"], "20240102", "20240103", ["no_such_col"])
    assert backend.get_calendar("20240101", "20240131") == ["20240102", "20240103"]
    assert backend.get_dividends_on_date("20240103") == _DIV_EXPECTED
    assert backend.get_dividends_on_date("20240102") == {}
    backend.set_dividend_bounds("20240102", "20240102")
    assert backend.get_dividends_on_date("20240102") == {}
    assert backend.get_dividends_on_date("20240103") == _DIV_EXPECTED
    assert {"ex_date", "stk_div", "cash_div"} <= backend._table_column_names("div")
    assert not {"end_date", "ann_date"} & backend._table_column_names("div")
    assert "div" in backend._table_columns
    with GenericSQLBackend(FULL_FORM, db_path) as b:
        assert len(b.query_bars(None, "20240102", "20240102")) > 0
    with pytest.raises(duckdb.Error):
        b._conn.execute("SELECT 1")
    b.close()
    backend._sql_cache.clear()
    a = backend.query_bars(["000001.SZ"], "20240101", "20240131")
    pd.testing.assert_frame_equal(a, backend.query_bars(["000001.SZ"], "20240101", "20240131"))
    assert len(backend._sql_cache) == 1
    backend.query_bars(["000001.SZ"], "20240101", "20240131", columns=["close", "vol"])
    both = backend.query_bars(None, "20240101", "20240131")
    assert len(backend._sql_cache) == 3
    assert set(both.index.get_level_values("symbol")) == {"000001.SZ", "600000.SH"}
    pd.testing.assert_frame_equal(a, backend.query_bars(["000001.SZ"], "20240101", "20240131"))
    empty = backend.query_bars([], "20240101", "20241231")
    assert len(empty) == 0 and list(empty.index.names) == ["trade_date", "symbol"]


def test_extensions_and_benchmark(backend, caplog):
    assert backend.get_st_map("20240102") == {"20240105": {"600000.SH"}}
    assert backend.get_stock_industries(["000001.SZ"]) == {"000001.SZ": "银行"}
    assert backend.get_stock_industries([]) == {}
    assert backend.get_recent_listings(60, "20240110") == {"000001.SZ", "600000.SH"}
    assert backend.get_recent_listings(30, "20240110") == {"600000.SH"}
    assert backend.get_index_members(["000300.SH", "000905.SH"], "20231201", "20240131") == {
        "20231229": {"000001.SZ", "600000.SH", "300750.SZ"}}
    assert backend.get_index_members([], "20240101", "20240131") == {}
    bm = backend.get_benchmark_bars("510300.SH", "20240102", "20240103")
    assert bm["hfq_close"].tolist() == pytest.approx([10.0, 12.1])
    assert isinstance(bm.index, pd.DatetimeIndex)
    assert backend.get_benchmark_bars(None, "20240102", "20240102")["hfq_close"].tolist() == [10.0]
    with caplog.at_level(logging.WARNING):
        fb = backend.get_benchmark_bars("000905.SH", "20240102", "20240102")
    assert fb["hfq_close"].tolist() == [5.0] and "退化为未复权" in caplog.text
    assert backend.get_benchmark_bars("999999.XX", "20240102", "20240103") is None


def test_reserved_dup_and_view(db_path, tmp_path):
    _exec(db_path, 'CREATE TABLE ev (ts_code VARCHAR, trade_date VARCHAR, "limit" VARCHAR,'
          ' "order" DOUBLE); INSERT INTO ev VALUES (\'000001.SZ\',\'20240102\',\'U\',3.5)')
    form_r = {**MINIMAL_FORM, "extra_fields": {"limit_flag": "ev.limit", "ord": "ev.order"}}
    with GenericSQLBackend(form_r, db_path) as b:
        row = b.query_bars(["000001.SZ"], "20240101", "20240105",
                           ["close", "limit_flag", "ord"]).loc[("20240102", "000001.SZ")]
        assert (row["limit_flag"], row["ord"], row["close"]) == ("U", 3.5, 10.5)
    with GenericSQLBackend(FULL_FORM, db_path) as b:
        assert len(b.query_bars(None, "20240101", "20241231")) > 0
    _exec(db_path, "INSERT INTO quotes_a VALUES ('000001.SZ','20240102',1,1,1,1,1,1,1,1)")
    with GenericSQLBackend(FULL_FORM, db_path) as b, pytest.raises(ValueError, match="重复"):
        b.query_bars(None, "20240101", "20241231")
    vp = str(tmp_path / "view.duckdb")
    _exec(vp, "CREATE TABLE daily (ts_code VARCHAR, trade_date VARCHAR, open DOUBLE, high DOUBLE,"
          " low DOUBLE, close DOUBLE, vol DOUBLE, amount DOUBLE, pre_close DOUBLE, up_limit DOUBLE,"
          " down_limit DOUBLE); CREATE TABLE adj (ts_code VARCHAR, trade_date VARCHAR,"
          " adj_factor DOUBLE); CREATE TABLE cal (cal_date VARCHAR); CREATE TABLE div (ts_code"
          " VARCHAR, ex_date VARCHAR, stk_div DOUBLE, cash_div DOUBLE); CREATE VIEW v_bars AS"
          " SELECT d.*, a.adj_factor FROM daily d LEFT JOIN adj a ON a.ts_code=d.ts_code AND"
          " a.trade_date=d.trade_date; INSERT INTO daily VALUES"
          " ('000001.SZ','20240102',10,10.8,9.9,10.5,100,1050,10,11,9);"
          " INSERT INTO adj VALUES ('000001.SZ','20240102',1.25)")
    fv = {"symbol": "ts_code", "date": "trade_date",
          **{f: f"v_bars.{f}" for f in ("open", "high", "low", "close", "vol", "adj_factor",
                                        "pre_close", "up_limit", "down_limit")},
          "extra_fields": {"amount": "v_bars.amount"}, "calendar_date": "cal.cal_date",
          "dividend_ex_date": "div.ex_date", "dividend_stk_div": "div.stk_div",
          "dividend_cash_div": "div.cash_div"}
    with GenericSQLBackend(fv, vp) as b:
        assert b.query_bars(["000001.SZ"], "20240102", "20240102").loc[
            ("20240102", "000001.SZ"), "adj_factor"] == 1.25
        assert list(b.query_bars(["000001.SZ"], "20240102", "20240102",
                                 ["adj_factor"]).columns) == ["adj_factor"]
    for i, (ddl, match) in enumerate((
        ("CREATE TABLE q AS SELECT ts_code, CAST(trade_date AS BIGINT) AS trade_date, open, high,"
         " close, vol, amount, adj_factor, pre_close, pe_ttm FROM quotes_a;"
         " DROP TABLE quotes_a; ALTER TABLE q RENAME TO quotes_a", "YYYYMMDD"),
        ("CREATE TABLE i (ts_code BIGINT, name VARCHAR); INSERT INTO i VALUES (1,'银行');"
         " DROP TABLE ind; ALTER TABLE i RENAME TO ind", "VARCHAR"),
    )):
        shutil.copy2(db_path, bad_db := str(tmp_path / f"bad_{i}.duckdb"))
        _exec(bad_db, ddl)
        with pytest.raises(ValueError, match=match):
            GenericSQLBackend(FULL_FORM, bad_db)


def test_sqlite_dup_null_and_bad_keys(tmp_path, db_path):
    with sqlite3.connect(sq := str(tmp_path / "old.db")) as c:
        c.execute("CREATE TABLE t (a INTEGER)")
    with pytest.raises(ValueError, match="不是 DuckDB 格式"):
        GenericSQLBackend(MINIMAL_FORM, sq)
    _exec(db_path,
          "INSERT INTO cal VALUES ('20240102',1); INSERT INTO ind VALUES ('600000.SH', NULL)")
    with GenericSQLBackend(FULL_FORM, db_path) as b:
        assert b.get_calendar("20240101", "20240131") == ["20240102", "20240103"]
        assert b.get_stock_industries(["000001.SZ", "600000.SH"]) == {"000001.SZ": "银行"}
    for tbl, row, match in (
        ("bench", ("510300.SH", "20240102", 10.5), r"重复的 \(代码, 交易日\) 键"),
        ("badj", ("510300.SH", "20240102", 2.1), "badj"),
    ):
        shutil.copy2(db_path, dup_db := str(tmp_path / f"dup_{tbl}.duckdb"))
        _exec(dup_db, f"INSERT INTO {tbl} VALUES (?,?,?)", list(row))
        with GenericSQLBackend(FULL_FORM, dup_db) as b, pytest.raises(ValueError, match=match):
            b.get_benchmark_bars("510300.SH", "20240102", "20240103")
