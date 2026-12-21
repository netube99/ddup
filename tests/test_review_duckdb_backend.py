"""TDD 审查回归 — DuckDB 迁移（行情后端与数据加载，F-MKT）。"""

import sqlite3
import sys

import duckdb
import pytest

from btcore.generic_sql import GenericSQLBackend, connect_market_db


def _sqlite(path, ddl: str) -> str:
    with sqlite3.connect(str(path)) as c:
        c.execute(ddl)
    return str(path)


def _form(q: str, cal: str, div: str, **extra) -> dict:
    cols = ("open", "high", "low", "close", "vol", "adj_factor", "pre_close", "up_limit",
            "down_limit")
    return {"symbol": "ts_code", "date": "trade_date", **{c: f"{q}.open" for c in cols},
            "calendar_date": f"{cal}.cal_date", "dividend_ex_date": f"{div}.ex_date",
            "dividend_stk_div": f"{div}.stk_div", "dividend_cash_div": f"{div}.cash_div", **extra}


def _brinson_provider(path) -> str:
    with duckdb.connect(str(path)) as c:
        c.execute(
            "CREATE TABLE index_member_all (ts_code VARCHAR, l1_name VARCHAR, l1_code VARCHAR);"
            "CREATE TABLE sw_daily (trade_date VARCHAR, ts_code VARCHAR, name VARCHAR,"
            " pct_change DOUBLE);"
            "CREATE TABLE index_weight (index_code VARCHAR, con_code VARCHAR,"
            " trade_date VARCHAR, weight DOUBLE);"
            "INSERT INTO index_member_all VALUES ('600036.SH','银行','801780.SI');"
            "INSERT INTO sw_daily VALUES ('20240603','801780.SI','银行',1.0);"
            "INSERT INTO index_weight VALUES ('000300.SH','600036.SH','20240603',30.0)")
    return str(path)


def test_connect_market_db_corrupt_file_fails_fast(tmp_path, monkeypatch):
    (path := tmp_path / "broken.duckdb").write_bytes(b"\x00" * 8 + b"DUCK@" + b"\x00" * 16)
    sleeps = []
    monkeypatch.setattr("btcore.generic_sql.time.sleep", sleeps.append)
    with pytest.raises(RuntimeError, match="无法只读打开行情库"):
        connect_market_db(str(path))
    assert sleeps == []


def test_schema_case_insensitive_and_null_key_diag(tmp_path):
    p1 = str(tmp_path / "mixed.duckdb")
    with duckdb.connect(p1) as c:
        c.execute('CREATE TABLE "Quotes" ("TS_CODE" VARCHAR,"TRADE_DATE" VARCHAR,"OPEN" DOUBLE);'
                  'CREATE TABLE "Cal" ("CAL_DATE" VARCHAR);'
                  'CREATE TABLE "Div" ("TS_CODE" VARCHAR,"EX_DATE" VARCHAR,'
                  '"STK_DIV" DOUBLE,"CASH_DIV" DOUBLE);'
                  "INSERT INTO \"Quotes\" VALUES ('000001.SZ','20240102',10.0)")
    with GenericSQLBackend(_form("Quotes", "Cal", "Div"), p1) as b:
        df = b.query_bars(None, "20240101", "20240105")
        assert len(df) == 1 and df.iloc[0]["open"] == 10.0

    p2 = str(tmp_path / "nullkey.duckdb")
    with duckdb.connect(p2) as c:
        c.execute("CREATE TABLE quotes (ts_code VARCHAR,trade_date VARCHAR,open DOUBLE);"
                  "CREATE TABLE aux (ts_code VARCHAR,trade_date VARCHAR,score DOUBLE);"
                  "CREATE TABLE cal (cal_date VARCHAR);"
                  "CREATE TABLE div (ts_code VARCHAR,ex_date VARCHAR,"
                  "stk_div DOUBLE,cash_div DOUBLE);"
                  "INSERT INTO quotes VALUES (NULL,'20240102',1.0);"
                  "INSERT INTO aux VALUES (NULL,'20240102',9.0)")
    with GenericSQLBackend(_form("quotes", "cal", "div", extra_fields={"score": "aux.score"}),
                           p2) as b, pytest.raises(ValueError, match="NULL"):
        b.query_bars(None, "20240101", "20240105", columns=["open", "score"])


def test_dump_brinson_and_fixtures_sqlite_and_ok(tmp_path, monkeypatch):
    import scripts.dump_brinson_data as bmod

    out = tmp_path / "out"
    sq_m = _sqlite(tmp_path / "m.db", "CREATE TABLE t (a INT)")
    monkeypatch.setattr(sys, "argv", ["dump_brinson_data.py", sq_m, "--out", str(out)])
    with pytest.raises(ValueError, match="不是 DuckDB 格式"):
        bmod.main()
    ok_m = _brinson_provider(tmp_path / "m.duckdb")
    sq_r = _sqlite(tmp_path / "r.db", "CREATE TABLE trade_log (id INT)")
    monkeypatch.setattr(sys, "argv", ["dump_brinson_data.py", ok_m, "--out", str(out),
                                      "--start", "20240101", "--end", "20241231",
                                      "--result-db", sq_r])
    with pytest.raises(ValueError, match="不是 DuckDB 格式"):
        bmod.main()
    monkeypatch.setattr(sys, "argv", ["dump_brinson_data.py", ok_m, "--out", str(out),
                                      "--start", "20240601", "--end", "20240630"])
    bmod.main()
    assert all((out / f).exists() for f in (
        "industry_map.parquet", "sw_returns.parquet", "benchmark_weights.parquet"))

    monkeypatch.setattr(sys, "argv", ["dump_fixtures.py"])
    import scripts.dump_fixtures as fmod

    monkeypatch.setattr(fmod, "DB_PATH", sq_m)
    monkeypatch.setattr(fmod, "FIXTURES_DIR", str(tmp_path / "fixtures"))
    with pytest.raises(ValueError, match="不是 DuckDB 格式"):
        fmod.main()
