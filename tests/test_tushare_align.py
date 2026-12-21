"""事件表日频对齐层回归（F-FAC-06）。"""

import duckdb
import pytest

try:
    from adapters.tushare import open_aligned_conn
except ImportError:
    pytest.skip("adapters/tushare.py 未配置（请从 .template 复制），跳过对齐层测试",
                allow_module_level=True)

from btcore.factors.ops import eval_op_expr
from btcore.generic_sql import GenericSQLBackend

CAL = [(f"202401{d:02d}", 0 if d in (1, 6, 7) else 1) for d in range(1, 11)]
OPEN_DAYS = [d for d, o in CAL if o]
_MINI_FORM = {
    "symbol": "ts_code", "date": "trade_date",
    **{c: f"quotes.{c}" for c in ("open", "high", "low", "close", "vol", "adj_factor",
                                 "pre_close", "up_limit", "down_limit")},
    "calendar_date": "trade_cal.cal_date", "dividend_ex_date": "dividend.ex_date",
    "dividend_stk_div": "dividend.stk_div", "dividend_cash_div": "dividend.cash_div",
    "tables": {"trade_cal": {"filter": {"exchange": "SSE", "is_open": 1}}},
    "extra_fields": {
        "rep_amount": "memory.ddup_repurchase_daily.amount",
        "insider_chg_vol": "memory.ddup_holdertrade_daily.change_vol",
        "insider_chg_ratio": "memory.ddup_holdertrade_daily.change_ratio",
        "holder_num": "memory.ddup_holdernumber_daily.holder_num",
        "pledge_p_total_ratio": "memory.ddup_pledge_daily.p_total_ratio",
        "pledge_h_total_ratio": "memory.ddup_pledge_daily.h_total_ratio",
    },
}


@pytest.fixture
def backend(tmp_path):
    db = str(tmp_path / "mini.duckdb")
    with duckdb.connect(db) as c:
        c.execute(
            "CREATE TABLE trade_cal (exchange VARCHAR,cal_date VARCHAR,is_open INT);"
            "CREATE TABLE quotes (ts_code VARCHAR,trade_date VARCHAR,open DOUBLE,high DOUBLE,"
            "low DOUBLE,close DOUBLE,vol DOUBLE,adj_factor DOUBLE,pre_close DOUBLE,"
            "up_limit DOUBLE,down_limit DOUBLE);"
            "CREATE TABLE dividend (ts_code VARCHAR,ex_date VARCHAR,stk_div DOUBLE,"
            "cash_div DOUBLE);"
            "CREATE TABLE repurchase (ts_code VARCHAR,ann_date VARCHAR,vol DOUBLE,amount DOUBLE);"
            "CREATE TABLE stk_holdertrade (ts_code VARCHAR,ann_date VARCHAR,in_de VARCHAR,"
            "change_vol DOUBLE,change_ratio DOUBLE);"
            "CREATE TABLE stk_holdernumber (ts_code VARCHAR,ann_date VARCHAR,holder_num DOUBLE);"
            "CREATE TABLE pledge_detail (ts_code VARCHAR,ann_date VARCHAR,"
            "p_total_ratio DOUBLE,h_total_ratio DOUBLE)")
        c.executemany("INSERT INTO trade_cal VALUES ('SSE',?,?)", CAL)
        c.executemany("INSERT INTO quotes VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
            ("000001.SZ", d, 10, 11, 9, 10.5, 1000, 1.0, 10.5, 11.0, 9.0) for d in OPEN_DAYS
        ] + [("002550.SZ", d, 6, 6.5, 5.8, 6.0, 2000, 1.0, 6.0, 6.5, 5.5) for d in OPEN_DAYS[2:]])
        c.execute(
            "INSERT INTO repurchase VALUES ('002550.SZ','20240106',1000,39401910.0),"
            "('002550.SZ','20240104',500,170000000.0),"
            "('000001.SZ','20240106',100,1.0),('000001.SZ','20240107',300,2.0);"
            "INSERT INTO stk_holdertrade VALUES ('000001.SZ','20240106','IN',100,0.01),"
            "('000001.SZ','20240107','DE',300,0.02);"
            "INSERT INTO stk_holdernumber VALUES ('000001.SZ','20240106',80000),"
            "('000001.SZ','20240107',90000);"
            "INSERT INTO pledge_detail VALUES ('000001.SZ','20240106',5.0,10.0),"
            "('000001.SZ','20240107',7.0,6.0);"
            "INSERT INTO dividend VALUES ('000001.SZ','20240108',0.0,0.1)")
    with open_aligned_conn(db) as conn, GenericSQLBackend(_MINI_FORM, conn=conn) as b:
        yield b


def test_alignment_dates_merge_and_no_dups(backend):
    df_all = backend.query_bars(None, "20240101", "20240110")
    dates = set(df_all.index.get_level_values("trade_date"))
    assert dates <= set(OPEN_DAYS) and not {"20240106", "20240107"} & dates
    assert not df_all.index.duplicated().any()
    df2 = backend.query_bars(["002550.SZ"], "20240101", "20240110", columns=["close", "rep_amount"])
    assert df2.loc[("20240108", "002550.SZ"), "rep_amount"] == 39401910.0
    assert df2.loc[("20240104", "002550.SZ"), "rep_amount"] == 170000000.0
    assert df2.loc[("20240109", "002550.SZ"), "rep_amount"] != 39401910.0
    row = df_all.loc[("20240108", "000001.SZ")]
    assert (row["rep_amount"], row["insider_chg_vol"], row["holder_num"],
            row["pledge_p_total_ratio"], row["pledge_h_total_ratio"]) == (3.0, -200.0, 90000, 7, 10)
    assert row["insider_chg_ratio"] == pytest.approx(-0.0125)
    ma3 = eval_op_expr(backend.query_bars(["000001.SZ"], "20240101", "20240110",
                                          columns=["close", "rep_amount"]), "ma(close, 3)")
    assert ma3.loc[("20240104", "000001.SZ")] == pytest.approx(10.5)
    assert ma3.loc[("20240108", "000001.SZ")] == pytest.approx(10.5)
    assert ma3.loc[("20240102", "000001.SZ")] != ma3.loc[("20240102", "000001.SZ")]
    assert backend.get_calendar("20240101", "20240110") == OPEN_DAYS
    assert backend.get_dividends_on_date("20240108") == {
        "000001.SZ": {"stk_div": 0.0, "cash_div": 0.1}}
