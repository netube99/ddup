"""Brinson 行业归因 — 向量化分解超额收益为配置/选股/交互效应。"""

import os

import duckdb
import pandas as pd

from btcore import database
from btcore.constants import TRADE_EVENT_PRIORITY
from btcore.generic_sql import connect_market_db

_DAILY_COLS = ("portfolio_return", "benchmark_return", "excess_return",
               "allocation", "selection", "interaction")
_SUM_MAP = (("total_portfolio_return", "portfolio_return"),
            ("total_benchmark_return", "benchmark_return"),
            ("total_excess_return", "excess_return"), ("allocation_effect", "allocation"),
            ("selection_effect", "selection"), ("interaction_effect", "interaction"),
            ("unexplained", "unexplained"))


def _err(msg: str) -> dict:
    return {"error": msg, "summary": {}, "industry_detail": {}, "daily": [], "exposure_summary": {}}


def _open_provider_db(db_path: str) -> duckdb.DuckDBPyConnection:
    return connect_market_db(db_path)


def _load_industry_map(conn) -> tuple[dict[str, str], list[str]]:
    """单次扫描 index_member_all，返回 ({ts_code: l1_name}, L1 代码表)。"""
    rows = conn.execute("SELECT ts_code, l1_name, l1_code FROM index_member_all").fetchall()
    return {r[0]: r[1] for r in rows}, sorted({r[2] for r in rows if r[2]})


def _load_sw_returns(conn, start: str, end: str, l1_codes: list[str]) -> pd.DataFrame:
    """读取 sw_daily L1 行业指数日收益率（小数）。"""
    if not l1_codes:
        return pd.DataFrame()
    ph = ",".join("?" * len(l1_codes))
    rows = conn.execute(
        f"SELECT trade_date, name, pct_change FROM sw_daily WHERE ts_code IN ({ph}) "
        "AND trade_date >= ? AND trade_date <= ? ORDER BY trade_date", [*l1_codes, start, end],
    ).fetchall()
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame([(d, n, (p or 0.0) / 100.0) for d, n, p in rows],
                      columns=["date", "industry", "ret"])
    return df.pivot_table(index="date", columns="industry", values="ret", aggfunc="first")


def _load_benchmark_weights(conn, index_code: str, start: str, end: str,
                            industry_map: dict[str, str]) -> pd.DataFrame:
    """读取 index_weight 并聚合归一化为每日基准行业权重。"""
    rows = conn.execute(
        "SELECT con_code, trade_date, weight FROM index_weight WHERE index_code=? "
        "AND trade_date >= ? AND trade_date <= ? ORDER BY trade_date", (index_code, start, end),
    ).fetchall()
    recs = [(d, industry_map[c], w or 0.0) for c, d, w in rows if c in industry_map]
    if not recs:
        return pd.DataFrame()
    g = pd.DataFrame(recs, columns=["date", "industry", "weight"])
    g = g.groupby(["date", "industry"], as_index=False)["weight"].sum()
    tot = g.groupby("date")["weight"].transform("sum")
    g = g[tot > 0].assign(weight=lambda df: df["weight"] / tot[tot > 0])
    if g.empty:
        return pd.DataFrame()
    return g.pivot_table(index="date", columns="industry", values="weight",
                         aggfunc="first", fill_value=0.0)


def _load_calendar_dates(conn, start: str, end: str) -> list[str]:
    """读取 SSE 开市交易日历；缺表或无数据返回空列表。"""
    try:
        rows = conn.execute(
            "SELECT DISTINCT cal_date FROM trade_cal WHERE exchange='SSE' AND is_open=1 "
            "AND cal_date >= ? AND cal_date <= ? ORDER BY cal_date", [start, end],
        ).fetchall()
        return [str(r[0]) for r in rows if r[0]]
    except duckdb.Error:
        return []


def _load_bars_for_symbols(conn, symbols: list[str], start: str, end: str) -> pd.DataFrame:
    """经注册关系半连接从 stk_factor_pro 拉取指定股票 bars。"""
    if not symbols:
        return pd.DataFrame()
    conn.register("_ddup_syms", pd.DataFrame({"symbol": list(symbols)}))
    try:
        df = conn.execute(
            "SELECT ts_code AS symbol, trade_date, close, pct_chg FROM stk_factor_pro "
            'WHERE ts_code IN (SELECT "symbol" FROM _ddup_syms) '
            "AND trade_date >= ? AND trade_date <= ? ORDER BY trade_date, ts_code", [start, end],
        ).df()
    finally:
        conn.unregister("_ddup_syms")
    return df if df.empty else df.set_index(["trade_date", "symbol"]).sort_index()


def _eod_shares_matrix(tdf: pd.DataFrame, dates: list[str]) -> pd.DataFrame:
    recs: list[tuple[str, str, int]] = []
    for sym, g in tdf.groupby("symbol", sort=False):
        q = prev_q = 0
        last_d = None
        for d, side, sh in zip(g["date"], g["side"], g["shares"]):
            q = q + sh if side == "BUY" else max(0, q - sh) if side == "SELL" else (
                sh if side == "STK_DIV" else q)
            if last_d is not None and d != last_d:
                recs.append((last_d, sym, prev_q))
            last_d, prev_q = d, q
        if last_d is not None:
            recs.append((last_d, sym, q))
    if not recs:
        return pd.DataFrame(index=dates)
    ev = pd.DataFrame(recs, columns=["date", "symbol", "shares"])
    union = sorted(set(dates) | set(ev["date"]))
    return (ev.pivot(index="date", columns="symbol", values="shares")
            .reindex(union).ffill().reindex(dates).fillna(0.0))


def _reconstruct_daily_holdings(trade_log_df: pd.DataFrame, bars_df: pd.DataFrame,
                                industry_map: dict[str, str],
                                calendar_dates: list[str] | None = None) -> pd.DataFrame:
    """向量化重建每日持仓行业权重与收益率（无成交日沿交易日轴结转）。"""
    if trade_log_df.empty:
        return pd.DataFrame()
    prio = trade_log_df["side"].map(TRADE_EVENT_PRIORITY).fillna(len(TRADE_EVENT_PRIORITY))
    tdf = trade_log_df.assign(_p=prio).sort_values(["date", "_p", "id"])
    bd = bars_df.index.get_level_values("trade_date").unique()
    lo, hi = min(bd), max(bd)
    dates = (sorted(d for d in set(calendar_dates) if lo <= d <= hi) or sorted(bd)
             if calendar_dates else sorted(bd))
    sl = _eod_shares_matrix(tdf, dates).stack()
    sl = sl[sl > 0]
    bcols = ["close"] + (["pct_chg"] if "pct_chg" in bars_df.columns else [])
    if sl.empty:
        return pd.DataFrame({"portfolio_return": 0.0}, index=pd.Index(dates, name="date"))
    sl.index.names = ["trade_date", "symbol"]
    pos = sl.rename("shares").to_frame().join(bars_df[bcols], how="inner")
    if pos.empty:
        return pd.DataFrame({"portfolio_return": 0.0}, index=pd.Index(dates, name="date"))
    pos["mv"] = pos["shares"] * pos["close"].astype(float)
    pct = pd.to_numeric(pos.get("pct_chg", 0.0), errors="coerce").fillna(0.0) / 100.0
    pos["wret"] = pos["mv"] * pct
    pos["ind"] = pos.index.get_level_values("symbol").map(industry_map)
    tot = pos.groupby(level="trade_date")[["mv", "wret"]].sum()
    p_ret = (tot["wret"] / tot["mv"].where(tot["mv"] > 0)).fillna(0.0)
    p_ret = p_ret.reindex(dates, fill_value=0.0).rename("portfolio_return")
    mapped = pos.dropna(subset=["ind"])
    if mapped.empty:
        return p_ret.to_frame().rename_axis("date")
    ig = mapped.groupby(["trade_date", "ind"])[["mv", "wret"]].sum()
    tmv = ig.index.get_level_values("trade_date").map(tot["mv"])
    iw = (ig["mv"] / tmv.where(tmv > 0)).unstack("ind").reindex(dates)
    ir = (ig["wret"] / ig["mv"].where(ig["mv"] > 0)).unstack("ind").reindex(dates)
    iw.columns, ir.columns = [f"{c}_weight" for c in iw], [f"{c}_return" for c in ir]
    return pd.concat([p_ret, iw, ir], axis=1).rename_axis("date")


def _brinson_mats(h_df, bw_d, sw, dates, inds, rb_tot=None):
    def p(df, sfx=""):
        x = df.reindex(index=dates, columns=[f"{i}{sfx}" for i in inds], fill_value=0.0)
        return x.fillna(0.0).astype(float).set_axis(inds, axis=1)
    wp, rp, wb, rb = p(h_df, "_weight"), p(h_df, "_return"), p(bw_d), p(sw)
    rb_t = (wb * rb).sum(axis=1) if rb_tot is None else rb_tot
    aw, ar = wp - wb, rp - rb
    return wp, rp, wb, rb, rb_t, aw * rb.sub(rb_t, axis=0), wb * ar, aw * ar


def _compute_brinson_daily(holdings_df, benchmark_weights, sw_returns) -> pd.DataFrame:
    """向量化逐日计算 Brinson-Fachler 三效应。"""
    bw_d = benchmark_weights.reindex(holdings_df.index).ffill()
    common = sorted(
        holdings_df.index.intersection(bw_d.dropna().index).intersection(sw_returns.index)
    )
    inds = sorted({c[:-7] for c in holdings_df.columns if c.endswith("_weight")}
                  | set(benchmark_weights.columns) | set(sw_returns.columns))
    if not common or not inds:
        return pd.DataFrame()
    _, _, _, _, rb_t, a_m, s_m, i_m = _brinson_mats(holdings_df, bw_d, sw_returns, common, inds)
    rp_t = holdings_df["portfolio_return"].reindex(common).fillna(0.0).astype(float)
    al, se, it = a_m.sum(axis=1), s_m.sum(axis=1), i_m.sum(axis=1)
    ex = rp_t - rb_t
    return pd.DataFrame({
        "portfolio_return": rp_t, "benchmark_return": rb_t, "excess_return": ex,
        "allocation": al, "selection": se, "interaction": it, "unexplained": ex - (al + se + it),
    }, index=pd.Index(common, name="date"))


def _aggregate_period(daily_df, holdings_df, benchmark_weights, sw_returns) -> dict:
    """向量化聚合全周期 summary、industry_detail、daily 与 exposure_summary。"""
    if daily_df.empty:
        return {"summary": {}, "industry_detail": {}, "daily": [], "exposure_summary": {}}
    summary = {k: round(float(daily_df[c].sum()), 8) for k, c in _SUM_MAP}
    bw_d = benchmark_weights.reindex(holdings_df.index).ffill()
    inds = sorted({c[:-7] for c in holdings_df.columns if c.endswith("_weight")}
                  | set(benchmark_weights.columns))
    common = sorted(holdings_df.index.intersection(bw_d.index)
                    .intersection(sw_returns.index).intersection(daily_df.index))
    rb_in = daily_df["benchmark_return"].reindex(common).fillna(0.0).astype(float)
    wp, rp, wb, rb, _, a_m, s_m, i_m = _brinson_mats(
        holdings_df, bw_d, sw_returns, common, inds, rb_tot=rb_in
    )
    pr, br, al, se, it = (wp * rp).sum(), (wb * rb).sum(), a_m.sum(), s_m.sum(), i_m.sum()
    n_h = len(holdings_df)
    detail = {}
    for ind in inds:
        col = f"{ind}_weight"
        awp = float(holdings_df[col].fillna(0).mean()) if col in holdings_df and n_h else 0.0
        awb = float(bw_d[ind].mean()) if ind in bw_d else 0.0
        a, s, x = float(al[ind]), float(se[ind]), float(it[ind])
        detail[ind] = {
            "avg_portfolio_weight": round(awp, 6), "avg_benchmark_weight": round(awb, 6),
            "active_weight": round(awp - awb, 6), "portfolio_return": round(float(pr[ind]), 8),
            "benchmark_return": round(float(br[ind]), 8), "allocation_effect": round(a, 8),
            "selection_effect": round(s, 8), "interaction_effect": round(x, 8),
            "total_contribution": round(a + s + x, 8),
        }
    avg_w = {c[:-7]: float(holdings_df[c].fillna(0).mean()) if n_h else 0.0
             for c in holdings_df.columns if c.endswith("_weight")}
    exposure = {}
    if avg_w:
        mi, ssq = max(avg_w, key=avg_w.get), sum(w * w for w in avg_w.values())
        exposure = {
            "max_single_industry_weight": round(avg_w[mi], 6), "max_single_industry_name": mi,
            "effective_n_industries": round(1.0 / ssq if ssq > 0 else 0.0, 2),
            "top3_industries": [{"name": n, "weight": round(w, 6)} for n, w in
                                sorted(avg_w.items(), key=lambda kv: kv[1], reverse=True)[:3]],
        }
    daily_list = [{"date": str(d), **{c: round(float(r[c]), 8) for c in _DAILY_COLS}}
                  for d, r in daily_df.sort_index().iterrows()]
    return {"summary": summary, "industry_detail": detail,
            "daily": daily_list, "exposure_summary": exposure}


def _finalize(tdf, bars_df, ind_map, bw_df, sw_df, cal=None, crop=None) -> dict:
    h_df = _reconstruct_daily_holdings(tdf, bars_df, ind_map, cal)
    if h_df.empty:
        return _err("持仓重建失败")
    h_df = h_df.loc[crop[0]:crop[1]] if crop else h_df
    d_df = _compute_brinson_daily(h_df, bw_df, sw_df)
    return _aggregate_period(d_df.loc[crop[0]:crop[1]] if crop and not d_df.empty else d_df,
                             h_df, bw_df, sw_df)


def _read_trades(bt_conn, run_id: int | None, start: str, end: str, *, use_range: bool):
    cols = {r[0] for r in bt_conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name='trade_log'"
    ).fetchall()}
    rf, rp, ts, te = "", [], start, end
    if "run_id" in cols:
        if run_id is None:
            run_id = bt_conn.execute("SELECT MAX(run_id) FROM runs").fetchone()[0]
        if run_id is not None:
            rf, rp = " AND run_id = ?", [run_id]
            rr = bt_conn.execute("SELECT start_date, end_date FROM runs WHERE run_id=?",
                                 [run_id]).fetchone()
            if rr and rr[0]:
                ts, te = rr[0], rr[1]
    cond = "date >= ? AND date <= ? AND " if use_range else ""
    params = [ts, te, *rp] if use_range else rp
    tdf = bt_conn.execute(
        f"SELECT id, date, symbol, side, shares FROM trade_log WHERE {cond}"
        f"side IN ('BUY', 'SELL', 'STK_DIV'){rf} ORDER BY date, id", params,
    ).df()
    return tdf, ts


def brinson_attribute(db_path: str, provider_db: str, start: str, end: str,
                      index_code: str = "000300.SH", run_id: int | None = None) -> dict:
    """从 DuckDB 回测库与行情库执行 Brinson 行业归因。"""
    bt_conn = database.connect_result_db(db_path, read_only=True)
    try:
        prov_conn = _open_provider_db(provider_db)
    except BaseException:
        bt_conn.close()
        raise
    try:
        ind_map, l1_codes = _load_industry_map(prov_conn)
        sw = _load_sw_returns(prov_conn, start, end, l1_codes)
        if sw.empty:
            return _err("sw_daily 无数据")
        bw = _load_benchmark_weights(prov_conn, index_code, start, end, ind_map)
        if bw.empty:
            return _err(f"benchmark_weights 无数据 (index_code={index_code})")
        tdf, ts = _read_trades(bt_conn, run_id, start, end, use_range=True)
        syms = sorted(tdf["symbol"].unique())
        if not syms:
            return _err("trade_log 无买卖记录")
        bars_df = _load_bars_for_symbols(prov_conn, syms, ts, end)
        if bars_df.empty:
            return _err("bars 数据为空")
        cal = _load_calendar_dates(prov_conn, ts, end)
        return _finalize(tdf, bars_df, ind_map, bw, sw, cal, (start, end) if ts != start else None)
    finally:
        bt_conn.close()
        prov_conn.close()


def brinson_attribute_from_files(
    result_db: str, industry_map: str, sw_returns: str, benchmark_weights: str,
    bars: str, run_id: int = 1, benchmark_code: str = "000300.SH",
) -> dict:
    """从本地 parquet 文件与回测结果库执行 Brinson 行业归因。"""
    for lbl, p in (("industry_map", industry_map), ("sw_returns", sw_returns),
                   ("benchmark_weights", benchmark_weights), ("bars", bars)):
        if not os.path.exists(p):
            raise FileNotFoundError(f"{lbl} 文件不存在: {p}")
    ind_df = pd.read_parquet(industry_map)
    if not {"ts_code", "l1_name"} <= set(ind_df.columns):
        raise ValueError("industry_map parquet 需含 ts_code 和 l1_name 列")
    sw_df, bw_df, bars_df = map(pd.read_parquet, (sw_returns, benchmark_weights, bars))
    if sw_df.empty:
        return _err("sw_returns 为空")
    if bw_df.empty:
        return _err(f"benchmark_weights 无数据 (index_code={benchmark_code})")
    if not isinstance(bars_df.index, pd.MultiIndex):
        if not {"trade_date", "symbol"} <= set(bars_df.columns):
            raise ValueError("bars parquet 需含 MultiIndex (trade_date, symbol) 或对应的列")
        bars_df = bars_df.set_index(["trade_date", "symbol"])
    if bars_df.empty:
        return _err("bars 数据为空")
    bt_conn = database.connect_result_db(result_db, read_only=True)
    try:
        tdf, ts = _read_trades(bt_conn, run_id, "", "", use_range=False)
    finally:
        bt_conn.close()
    if tdf.empty:
        return _err("trade_log 无买卖记录")
    if ts and min(str(d) for d in bars_df.index.get_level_values("trade_date")) > ts:
        return _err(f"bars 起点晚于 run {run_id} 起点 {ts}：请从 run 起点重新导出")
    return _finalize(tdf, bars_df, dict(zip(ind_df["ts_code"], ind_df["l1_name"])), bw_df, sw_df)
