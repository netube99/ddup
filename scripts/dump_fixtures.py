"""Dump market database to parquet fixtures in tests/fixtures/."""
import sys
from pathlib import Path

import pandas as pd

from adapters.tushare import get_default_db_path
from btcore.generic_sql import connect_market_db

DB_PATH = get_default_db_path()
if len(sys.argv) > 1:
    raise SystemExit("dump_fixtures.py 不接受参数，直接运行: python scripts/dump_fixtures.py")
FIXTURES_DIR = str(Path(__file__).resolve().parents[1] / "tests/fixtures")
START, END, INDEX_CODE = "20240601", "20240701", "000300.SH"
EXTRA_START, EXTRA_END = "20200820", "20200825"
BAR_COLUMNS = [
    "ts_code", "trade_date", "open", "high", "low", "close", "open_hfq", "high_hfq", "low_hfq",
    "close_hfq", "pre_close", "pct_chg", "vol", "amount", "adj_factor", "turnover_rate",
    "volume_ratio", "pe", "pe_ttm", "pb", "ps", "ps_ttm", "dv_ratio", "dv_ttm", "total_mv",
    "circ_mv", "atr_hfq", "rsi_hfq_12", "bias2_hfq", "roc_hfq", "ma_hfq_20", "ema_hfq_5",
    "ema_hfq_10", "ema_hfq_20", "ema_hfq_60",
]
def _bars_select_clause() -> str:
    """Qualify BAR_COLUMNS with s. for stk_factor_pro LEFT JOIN bak_basic."""
    return ", ".join(f"s.{col}" for col in BAR_COLUMNS)
def _write(name: str, df: pd.DataFrame) -> None:
    path = Path(FIXTURES_DIR) / f"{name}.parquet"
    df.to_parquet(path)
    print(f"[Dump] {name}.parquet rows={len(df)} cols={len(df.columns)} "
          f"size={path.stat().st_size / 1024:.1f} KB")
def _q_syms(conn, sql_fmt: str, syms: list[str], extra: list) -> pd.DataFrame:
    return conn.execute(sql_fmt.format(",".join("?" * len(syms))), syms + extra).df() \
        if syms else pd.DataFrame()
def main() -> None:
    Path(FIXTURES_DIR).mkdir(parents=True, exist_ok=True)
    with connect_market_db(DB_PATH) as conn:
        col = lambda sql, params: [r[0] for r in conn.execute(sql, params).fetchall()]  # noqa: E731
        iw = ("SELECT DISTINCT con_code FROM index_weight "
              "WHERE index_code=? AND trade_date BETWEEN ? AND ?")
        div_s = col("SELECT DISTINCT ts_code FROM dividend WHERE div_proc='实施' AND ex_date "
                    "IS NOT NULL AND stk_div > 0 AND ex_date BETWEEN ? AND ?", (START, END))
        syms = list({*col(iw, (INDEX_CODE, START, END)), *div_s})
        pre = f"{int(START[:4]) - 2}{START[4:8]}"
        st_syms = list(set(col(iw, (INDEX_CODE, pre, END))))
        extra_s = col("SELECT DISTINCT ts_code FROM stk_limit WHERE (ts_code LIKE '300%' OR "
                      "ts_code LIKE '301%') AND trade_date BETWEEN ? AND ?",
                      (EXTRA_START, EXTRA_END))
        lim = ("SELECT trade_date, ts_code, up_limit, down_limit, pre_close FROM stk_limit "
               "WHERE ts_code IN ({}) AND trade_date BETWEEN ? AND ?")
        bars = _q_syms(conn, f"SELECT {_bars_select_clause()}, b.eps AS eps FROM stk_factor_pro s "
                       "LEFT JOIN bak_basic b ON b.ts_code=s.ts_code AND b.trade_date=s.trade_date "
                       "WHERE s.ts_code IN ({}) AND s.trade_date BETWEEN ? AND ?",
                       syms, [START, END])
        _write("bars", bars.rename(columns={"ts_code": "symbol"}) if not bars.empty else bars)
        for name, sql, s_list, span in (
            ("dividends", "SELECT ts_code, stk_div, cash_div, ex_date, ann_date, div_proc "
             "FROM dividend WHERE ts_code IN ({}) AND div_proc='实施' AND ex_date IS NOT NULL "
             "AND ex_date BETWEEN ? AND ?", syms, [START, END]),
            ("st", "SELECT ts_code, trade_date, type FROM stock_st "
             "WHERE ts_code IN ({}) AND trade_date BETWEEN ? AND ? AND type='ST'",
             st_syms, [pre, END]),
            *((t, f"SELECT * FROM {t} WHERE ts_code IN ({{}}) AND trade_date BETWEEN ? AND ?",
               syms, [START, END]) for t in ("moneyflow", "cyq_perf", "margin_detail")),
        ):
            _write(name, _q_syms(conn, sql, s_list, span))
        _write("limits", pd.concat([_q_syms(conn, lim, syms, [START, END]),
               _q_syms(conn, lim, extra_s, [EXTRA_START, EXTRA_END])],
               ignore_index=True).drop_duplicates())
        for name, sql, params in (
            ("components", "SELECT index_code, con_code, trade_date, weight FROM index_weight "
             "WHERE index_code=? AND trade_date BETWEEN ? AND ?", [INDEX_CODE, START, END]),
            ("benchmark_bars", "SELECT trade_date, close AS hfq_close FROM idx_factor_pro "
             "WHERE ts_code=? AND trade_date BETWEEN ? AND ? ORDER BY trade_date",
             [INDEX_CODE, START, END]),
            ("trade_cal", "SELECT cal_date, is_open, exchange FROM trade_cal "
             "WHERE exchange='SSE' AND cal_date BETWEEN ? AND ? ORDER BY cal_date", [START, END]),
        ):
            _write(name, conn.execute(sql, params).df())
    mb = sum(p.stat().st_size for p in Path(FIXTURES_DIR).glob("*.parquet")) / 1048576
    print(f"Total size: {mb:.2f} MB\nDone.")

if __name__ == "__main__":
    main()
