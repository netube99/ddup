"""Pure portfolio and trade statistics (no DB/provider/engine dependencies)."""
import logging
from collections import defaultdict, deque

import numpy as np
import pandas as pd

from btcore.constants import CAL_DAYS_ANNUAL, TRADE_EVENT_PRIORITY
from btcore.types import benchmark_price_column

logger = logging.getLogger(__name__)


def _sdiv(num: float, den: float, default: float = 0.0) -> float:
    return num / den if den > 0 else default


def _period_returns(dates: pd.DatetimeIndex, vals: np.ndarray, freq: str) -> dict[str, float]:
    if len(vals) < 2:
        return {}
    pe = pd.Series(vals, index=dates).groupby(dates.dt.to_period(freq)).last()
    if len(pe) < 2:
        return {}
    arr = pe.to_numpy()
    return dict(zip((str(p) for p in pe.index[1:]), arr[1:] / arr[:-1] - 1.0))


def _drawdown(vals: np.ndarray) -> tuple[float, int, bool]:
    peaks = np.maximum.accumulate(vals)
    dds = np.divide(peaks - vals, peaks, out=np.zeros(len(vals)), where=peaks > 0)
    end_i = int(np.argmax(dds))
    if (max_dd := float(dds[end_i])) <= 0:
        return 0.0, 0, False
    after = vals[end_i:]
    rec = after >= peaks[end_i]
    return (max_dd, int(np.argmax(rec)), False) if np.any(rec) else (max_dd, len(after), True)


def _norm_net(dt, sym, side, sh, px, net) -> float:
    if net is None or pd.isna(net):
        logger.warning("trade_log 缺 net_amount，回退裸价口径（%s %s %s）", dt, sym, side)
        return (px * sh) if side == "SELL" else -(px * sh)
    return float(net)


def _round_trips(
    trades: pd.DataFrame, div_log: pd.DataFrame, adf: pd.DataFrame, holdings: dict | None
) -> dict:
    if trades.empty and div_log.empty:
        return {"trip_detail": [], "open_positions": [], "summary": {}}
    nets = trades["net_amount"] if "net_amount" in trades else [None] * len(trades)
    trigs = trades["trigger"] if "trigger" in trades else [""] * len(trades)
    events = [
        (dt, sym, side, int(sh), _norm_net(dt, sym, side, int(sh), float(px), net), t or "")
        for dt, sym, side, sh, px, net, t in zip(
            trades["date"], trades["symbol"], trades["side"],
            trades["shares"], trades["price"], nets, trigs,
        )
    ] if not trades.empty else []
    if not div_log.empty:
        events += [(dt, s, "DIV", 0, abs(float(n)), "")
                   for dt, s, n in zip(div_log["date"], div_log["symbol"], div_log["net_amount"])]
    events.sort(key=lambda e: (e[0], TRADE_EVENT_PRIORITY.get(e[2], 3)))

    def _rec(sym, lot, exit_dt, sh, pnl, days, **extra):
        return {"symbol": sym, "entry_date": lot[2], "exit_date": exit_dt, "shares": int(sh),
                "pnl": pnl, "pnl_pct": _sdiv(pnl, extra.get("cost_basis", lot[1])),
                "holding_days": days, "dividend_received": extra.pop("div"), **extra}

    lots: dict[str, deque] = defaultdict(deque)  # [shares, cost_incl_fee, buy_date, div]
    trips: list[dict] = []
    for dt, sym, side, sh, net, trig in events:
        q = lots[sym]
        if side == "BUY":
            q.append([sh, abs(net), dt, 0.0])
        elif side == "DIV" and net > 0 and (open_sh := sum(x[0] for x in q)) > 0:
            for lot in q:
                lot[3] += lot[0] * (net / open_sh)
        elif side == "STK_DIV" and (open_sh := sum(x[0] for x in q)) > 0:
            for lot in q:
                lot[0] = int(lot[0] * (sh / open_sh))
            if (diff := sh - sum(x[0] for x in q)) > 0:
                q[0][0] += diff
        elif side == "SELL":
            rem, sell_ts = sh, pd.Timestamp(dt)
            while rem > 0 and q:
                lot = q[0]
                m = min(rem, lot[0])
                m_cost, m_div = lot[1] * (m / lot[0]), lot[3] * (m / lot[0])
                pnl = net * (m / sh) - m_cost + m_div
                days = (sell_ts - pd.Timestamp(lot[2])).days
                trips.append(_rec(sym, lot, dt, m, pnl, days, div=m_div, sell_trigger=trig))
                trips[-1]["pnl_pct"] = _sdiv(pnl, m_cost)
                if m >= lot[0]:
                    q.popleft()
                else:
                    lot[0], lot[1], lot[3] = lot[0] - m, lot[1] - m_cost, lot[3] - m_div
                rem -= m
            if rem > 0:
                logger.warning("SELL 超出 lot：%s %s 卖 %d 股，%d 股无匹配", dt, sym, sh, rem)

    px_map = {s: float(lp) for s, h in (holdings or {}).items()
              if (lp := getattr(h, "last_price", None)) is not None and lp > 0}
    end_ts = pd.Timestamp(adf["date"].iloc[-1])
    opens = [
        _rec(sym, lot, None, lot[0], pnl, (end_ts - pd.Timestamp(lot[2])).days,
             div=lot[3], cost_basis=lot[1])
        for sym, q in lots.items() for lot in q
        for pnl in (lot[0] * px_map.get(sym, _sdiv(lot[1], lot[0])) - lot[1] + lot[3],)
    ]
    wins, losses = sum(t["pnl"] > 0 for t in trips), sum(t["pnl"] < 0 for t in trips)
    r_div = sum(t["dividend_received"] for t in trips)
    return {"trip_detail": trips, "open_positions": opens, "summary": {
        "total_round_trips": len(trips), "open_positions": len(opens),
        "total_realized_pnl": sum(t["pnl"] for t in trips),
        "total_unrealized_pnl": sum(p["pnl"] for p in opens),
        "win_count": wins, "loss_count": losses, "win_loss_ratio": _sdiv(wins, losses),
        "total_dividend_received": r_div,
        "total_dividend_accrued": r_div + sum(p["dividend_received"] for p in opens),
        "avg_pnl": np.mean([t["pnl"] for t in trips]) if trips else 0.0,
        "avg_holding_days": np.mean([t["holding_days"] for t in trips]) if trips else 0.0,
    }}


def _symbol_contrib(trades: pd.DataFrame, div_log: pd.DataFrame, trips: list, opens: list) -> dict:
    if trades.empty:
        return {}
    bs = trades[trades["side"].isin(["BUY", "SELL"])]
    flow = {s: 0.0 for s in trades["symbol"].unique()}
    if not bs.empty:
        flow.update(bs.groupby("symbol")["net_amount"].sum().to_dict())
    div_m = div_log.groupby("symbol")["net_amount"].sum().abs().to_dict() if len(div_log) else {}
    rlz, unr = defaultdict(float), defaultdict(float)
    for t in trips:
        rlz[t["symbol"]] += t["pnl"] - t["dividend_received"]
    for p in opens:
        unr[p["symbol"]] += p["pnl"] - p["dividend_received"]
    return {
        s: {"realized_pnl": r, "unrealized_pnl": u, "dividend_received": d,
            "total_contribution": r + u + d}
        for s in set(flow) | set(rlz) | set(unr)
        for r in (rlz[s] if s in rlz else (0.0 if s in unr else flow.get(s, 0.0)),)
        for u, d in ((unr[s], div_m.get(s, 0.0)),)
    }


def _benchmark_compare(
    adf: pd.DataFrame, bdf: pd.DataFrame | None, annual_days: int, rf_rate: float
) -> dict:
    if bdf is None or bdf.empty:
        return {}
    a = adf.set_index("date").sort_index()
    b = (bdf.set_index("date") if "date" in bdf else bdf.copy()).sort_index()
    b.index = pd.to_datetime(b.index).strftime("%Y%m%d")
    common = a.index.intersection(b.index)
    if (col := benchmark_price_column(b) if len(common) >= 2 else None) is None:
        return {}
    sv, bv = a.loc[common, "total_value"].values, b.loc[common, col].values
    sr, br = sv[1:] / sv[:-1] - 1.0, bv[1:] / bv[:-1] - 1.0
    rf, sq = _sdiv(rf_rate, annual_days), np.sqrt(annual_days)
    beta = float(np.cov(sr, br, ddof=1)[0, 1] / v) if (
        v := float(np.var(br, ddof=1)) if len(br) > 1 else 0.0
    ) > 0 else 0.0
    ex = sr - br
    ex_std = float(np.std(ex, ddof=1)) if len(ex) > 1 else 0.0
    sr_m, br_m = (np.mean(sr) if len(sr) else 0.0), (np.mean(br) if len(br) else 0.0)
    b_tot = _sdiv(bv[-1], bv[0], 1.0) - 1.0
    init_v = float(a.loc[common, "initial_capital"].iloc[0]) if "initial_capital" in a else sv[0]
    ny, b_nav = ((len(bv) - 1) / annual_days if annual_days > 0 else 0), bv / bv[0]
    return {
        "alpha": ((sr_m - rf) - beta * (br_m - rf)) * annual_days, "beta": beta,
        "information_ratio": float(np.mean(ex) / ex_std * sq) if ex_std > 0 else 0.0,
        "tracking_error": ex_std * sq, "benchmark_total_return": b_tot,
        "benchmark_annual_return": (1 + b_tot) ** (1 / ny) - 1 if ny > 0 else 0.0,
        "benchmark_max_drawdown": float(np.min(b_nav / np.maximum.accumulate(b_nav) - 1.0)),
        "strategy_total_return": float(_sdiv(sv[-1], init_v, 1.0) - 1.0),
    }


def calculate_statistics(
    account_daily_df: pd.DataFrame, trade_log_df: pd.DataFrame,
    benchmark_df: pd.DataFrame | None = None, risk_free_rate: float = 0.02,
    annual_days: int = CAL_DAYS_ANNUAL, holdings: dict | None = None,
) -> dict:
    """Compute full portfolio, round-trip, cost, friction, and benchmark statistics."""
    if account_daily_df.empty:
        return {"error": "account_daily 为空, 无法计算统计指标"}
    tv = account_daily_df["total_value"].values
    init_cap = account_daily_df["initial_capital"].iloc[0]
    n_days, avg_tv, sq = len(tv), np.mean(tv), np.sqrt(annual_days)
    total_ret = _sdiv(tv[-1], init_cap, 1.0) - 1.0
    n_years = n_days / annual_days if n_days > 0 else 1.0
    ann_ret = (1.0 + total_ret) ** (1.0 / n_years) - 1.0 if n_years > 0 else 0.0
    rets = np.insert(
        np.divide(tv[1:], tv[:-1], out=np.ones(n_days - 1), where=tv[:-1] > 0) - 1.0,
        0, _sdiv(tv[0], init_cap, 1.0) - 1.0,
    )
    dates = pd.to_datetime(account_daily_df["date"], format="%Y%m%d")
    vol = np.std(rets, ddof=1) if len(rets) > 1 else 0.0
    mean_ex = float(np.mean(rets - _sdiv(risk_free_rate, annual_days))) if len(rets) else 0.0
    dvol = np.std(d, ddof=1) if len(d := rets[rets < 0]) > 1 else 0.0
    max_dd, dd_rec, dd_unrec = _drawdown(np.concatenate(([init_cap], tv)) if init_cap > 0 else tv)
    p_days, l_days = int(np.sum(rets > 0)), int(np.sum(rets < 0))

    if trade_log_df.empty:
        trades = div_log = trade_log_df
    else:
        is_div = trade_log_df["side"] == "DIV"
        trades, div_log = trade_log_df[~is_div], trade_log_df[is_div]
    ex_tr = trades[trades["side"].isin(["BUY", "SELL"])]
    buys, sells = ex_tr[ex_tr["side"] == "BUY"], ex_tr[ex_tr["side"] == "SELL"]
    nh = account_daily_df["n_holdings"].astype(float) if "n_holdings" in account_daily_df else None
    has_nh = nh is not None and len(nh) > 0
    avg_pos = float(nh.mean()) if has_nh else (
        trades.groupby("date")["symbol"].nunique().mean()
        if not trades.empty and trades["date"].nunique() > 0 else 0.0
    )
    total_turn = float(trades["turnover"].sum()) if not trades.empty else 0.0
    rt = _round_trips(trades, div_log, account_daily_df, holdings)
    trips = rt["trip_detail"]
    grp: dict[str, list] = defaultdict(list)
    for t in trips:
        grp[t.get("sell_trigger") or "UNKNOWN"].append(t)
    sell_src = {
        k: {"count": len(ts), "total_pnl": float(sum(p)), "avg_pnl": float(np.mean(p)),
            "win_rate": float(np.mean([v > 0 for v in p])),
            "avg_holding_days": float(np.mean([t["holding_days"] for t in ts]))}
        for k, ts in sorted(grp.items()) for p in ([t["pnl"] for t in ts],)
    }
    costs = {} if trades.empty else {
        "buy_commission": buys["commission"].sum(), "sell_commission": sells["commission"].sum(),
        "stamp_tax": (tax := sells["stamp_tax"].sum()),
        "transfer_fee": (xfer := trades["transfer_fee"].sum()),
        "slippage": (slip := trades["slippage_amount"].sum()),
        "total_cost": trades["commission"].sum() + tax + xfer + slip,
    }
    tc = float(costs["total_cost"]) if costs else 0.0
    held = account_daily_df[nh > 0] if has_nh else None
    act_d = int(ex_tr["date"].nunique()) if not ex_tr.empty else 0
    apv = float((held["total_value"] / nh[nh > 0]).mean()) if has_nh and len(held) else 0.0
    return {
        "total_return": total_ret, "annualized_return": ann_ret, "initial_capital": init_cap,
        "final_value": tv[-1], "total_days": n_days,
        "start_date": dates.iloc[0].strftime("%Y-%m-%d"),
        "end_date": dates.iloc[-1].strftime("%Y-%m-%d"),
        "monthly_returns": _period_returns(dates, tv, "M"),
        "yearly_returns": _period_returns(dates, tv, "Y"),
        "annualized_volatility": vol * sq,
        "sharpe": (mean_ex / vol * sq) if vol > 0 else 0.0,
        "sortino": (mean_ex / dvol * sq) if dvol > 0 else 0.0,
        "max_drawdown": max_dd, "max_drawdown_recovery_days": dd_rec,
        "max_dd_unrecovered": dd_unrec, "calmar": _sdiv(ann_ret, max_dd),
        "profit_days": p_days, "loss_days": l_days, "win_rate": _sdiv(p_days, p_days + l_days),
        "trade_count": len(ex_tr), "buy_count": len(buys), "sell_count": len(sells),
        "unique_symbols": int(ex_tr["symbol"].nunique()) if not ex_tr.empty else 0,
        "daily_avg_turnover": _sdiv(total_turn, n_days),
        "avg_positions": avg_pos, "turnover_rate": _sdiv(total_turn, avg_tv),
        "round_trip": rt, "sell_source": sell_src,
        "symbol_contribution": _symbol_contrib(trades, div_log, trips, rt["open_positions"]),
        "cost_breakdown": costs,
        "trading_friction": {
            "total_cost": tc, "cost_per_trade": _sdiv(tc, len(ex_tr)),
            "cost_pct_of_turnover": _sdiv(tc, total_turn),
            "annualized_cost_drag": (tc / avg_tv) / n_years if avg_tv > 0 and n_years > 0 else 0.0,
            "cost_pct_of_gross_profit": _sdiv(tc, sum(t["pnl"] for t in trips if t["pnl"] > 0)),
            "no_cost_total_return": (_sdiv(tv[-1] + tc, init_cap, 1.0) - 1.0) if costs else 0.0,
            "slippage_share": _sdiv(float(costs["slippage"]), tc) if costs else 0.0,
        },
        "management_complexity": {
            "max_positions": int(nh.max()) if has_nh else 0,
            "avg_trades_per_day": _sdiv(len(ex_tr), n_days),
            "avg_trades_per_active_day": _sdiv(len(ex_tr), act_d),
            "max_trades_per_day": int(ex_tr.groupby("date").size().max()) if not ex_tr.empty else 0,
            "active_day_ratio": _sdiv(act_d, n_days),
            "avg_buy_amount": float(buys["turnover"].mean()) if len(buys) else 0.0,
            "min_buy_amount": float(buys["turnover"].min()) if len(buys) else 0.0,
            "avg_position_value": apv,
        },
        "benchmark_compare": _benchmark_compare(
            account_daily_df, benchmark_df, annual_days, risk_free_rate
        ),
    }
