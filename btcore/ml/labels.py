"""ML training labels: cross-sectional forward returns and holding-scope replay."""
import logging

import duckdb
import pandas as pd

from btcore import database
from btcore.ml.runtime import assemble_feature_value, compute_state_features
from btcore.ml.spec import ModelSpec
from btcore.types import Holding

logger = logging.getLogger(__name__)
_REPLAY_EVENT_PRIORITY = {"DIV": 0, "STK_DIV": 0, "ADJUST": 0, "SELL": 1, "BUY": 2}
TRADE_LOG_SELECT_COLS = ("symbol", "date", "side", "trigger", "price", "shares", "net_amount")
_ORPHAN_MSG = {"STK_DIV": "送转无对应持仓，跳过", "DIV": "红利无对应持仓，跳过"}


def xs_forward_return(panel: pd.DataFrame, horizon: int) -> pd.DataFrame:
    """Cross-sectional pct-ranked N-day forward return (hfq) plus raw fwd_ret."""
    if horizon < 1:
        raise ValueError(f"horizon 必须 >= 1: {horizon}")
    close = panel["close_hfq"]
    fwd = close.groupby(level="symbol", sort=False).shift(-horizon) / close - 1.0
    label = fwd.groupby(level="trade_date", sort=False).rank(pct=True)
    return pd.DataFrame({"label": label, "fwd_ret": fwd}, index=panel.index)


def _resolve_run_id(db: duckdb.DuckDBPyConnection, run_id: int | None) -> int:
    if run_id is not None:
        return run_id
    if not db.execute("SELECT 1 FROM information_schema.tables WHERE table_name='runs'").fetchone():
        raise ValueError("结果库缺少 runs 表，无法定位 trade_log 所属 run")
    if (n_runs := db.execute("SELECT COUNT(*) FROM runs").fetchone()[0]) == 0:
        raise ValueError("结果库 runs 表为空，无可用回测 run")
    chosen = (
        db.execute("SELECT MAX(run_id) FROM runs WHERE status = 'completed'").fetchone()[0]
        or db.execute("SELECT MAX(run_id) FROM runs").fetchone()[0]
    )
    if n_runs > 1:
        logger.warning("[ML标签] 结果库含 %d 个 run，缺省取 run_id=%d", n_runs, chosen)
    return chosen


def extract_trade_pairs(result_db_path: str, run_id: int | None = None) -> pd.DataFrame:
    """Reconstruct complete holding rounds (0 -> >0 -> 0) from result DB trade_log."""
    cols = ", ".join(TRADE_LOG_SELECT_COLS)
    db = database.connect_result_db(result_db_path, read_only=True)
    try:
        rid = _resolve_run_id(db, run_id)
        rows = db.execute(
            f"SELECT {cols} FROM trade_log WHERE run_id = ? ORDER BY date, id", (rid,)
        ).fetchall()
    finally:
        db.close()

    rows.sort(key=lambda r: (r[1], _REPLAY_EVENT_PRIORITY.get(r[2], 3)))
    open_r: dict[str, dict] = {}
    rounds: list[dict] = []
    for sym, dt, side, trig, px, sh, net in rows:
        if side == "ADJUST":
            continue
        r = open_r.get(sym)
        if side != "BUY" and r is None:
            logger.warning("[ML标签] %s %s %s", dt, sym, _ORPHAN_MSG.get(side, "卖出无对应买入"))
            continue
        if side == "BUY":
            r = r or open_r.setdefault(sym, {
                "symbol": sym, "shares": 0, "buy_date": dt, "buy_shares": 0,
                "buy_cost": 0.0, "pnl": 0.0, "sell_date": None, "trigger": None, "events": [],
            })
            r["shares"], r["buy_shares"] = r["shares"] + sh, r["buy_shares"] + sh
            r["buy_cost"], r["pnl"] = r["buy_cost"] + sh * px, r["pnl"] + net
        elif side == "STK_DIV":
            r["shares"] = r["buy_shares"] = sh
        elif side == "DIV":
            r["pnl"] += net
        else:
            r["shares"], r["pnl"], r["sell_date"], r["trigger"] = (
                r["shares"] - sh, r["pnl"] + net, dt, trig
            )
        r["events"].append((dt, side, px, sh, net))
        if side not in ("BUY", "STK_DIV", "DIV") and r["shares"] <= 0:
            del open_r[sym]
            if r["shares"] < 0:
                logger.warning("[ML标签] %s %s 卖出股数超过买入(%d股)，跳过", dt, sym, -r["shares"])
            else:
                rounds.append({
                    "symbol": sym, "buy_date": r["buy_date"], "sell_date": r["sell_date"],
                    "buy_price": round(r["buy_cost"] / r["buy_shares"], 4),
                    "pnl": round(r["pnl"], 2), "trigger": r["trigger"], "events": r["events"],
                })
    for sym, r in open_r.items():
        logger.warning("[ML标签] %s 期末未平仓回合跳过（%d 股）", sym, r["shares"])
    return pd.DataFrame(rounds)


def _entry_price_path(ev: list, pre_map: dict, buy_dt: str, fb: float, dates: list) -> dict:
    if not ev:
        return {d: fb for d in dates}
    cost = shares = None
    entry, k, path, buy_ts = fb, 0, {}, pd.Timestamp(buy_dt)
    for d in dates:
        while k < len(ev) and ev[k][0] <= d:
            ev_dt, side, px, ev_sh, net = ev[k]
            k += 1
            if side == "BUY":
                cost, shares, entry = (
                    (px * ev_sh, ev_sh, px) if cost is None
                    else (cost + px * ev_sh, shares + ev_sh, (cost + px * ev_sh) / (shares + ev_sh))
                )
            elif side == "STK_DIV":
                entry *= (shares / ev_sh) if (shares and ev_sh > 0) else 1.0
                shares = ev_sh
            elif side == "DIV":
                cost = max(0.0, cost - net) if cost is not None else None
                pre = pre_map.get(ev_dt)
                if cost is not None and shares and pre is not None and pre > 0:
                    days = (pd.Timestamp(ev_dt) - buy_ts).days
                    tax = 0.20 if days <= 30 else (0.10 if days <= 365 else 0.0)
                    entry *= pre / (pre + net / (shares * (1.0 - tax)))
            else:
                cost = cost * ((shares - ev_sh) / shares) if cost and shares > 0 else cost
                shares -= ev_sh
        path[d] = entry
    return path


def build_guard_samples(
    panel: pd.DataFrame, pairs_df: pd.DataFrame, spec: ModelSpec, lookahead: int
) -> pd.DataFrame:
    """Build daily holding-scope samples with replayed Holding state features."""
    feat_cols = spec.feature_order
    cal = panel.index.get_level_values("trade_date").unique().sort_values()
    dpos, groups = {d: k for k, d in enumerate(cal)}, {
        s: g for s, g in panel.groupby(level="symbol", sort=False)
    }
    samples = []
    for pos in pairs_df.itertuples(index=False):
        if (g := groups.get(pos.symbol)) is None:
            continue
        dts = g.index.get_level_values("trade_date")
        bars = g[(dts >= pos.buy_date) & (dts <= pos.sell_date)]
        if len(bars) < 3:
            logger.warning("[ML标签] %s 回合仅 %d 日，跳过", pos.symbol, len(bars))
            continue
        is_pos = pos.trigger == "TREND_BREAK" and pos.pnl < 0
        dates = list(bars.index.get_level_values("trade_date"))
        buy_p, sell_p = dpos.get(pos.buy_date), dpos.get(pos.sell_date)
        pre_map = dict(zip(dates, bars["pre_close"])) if "pre_close" in bars.columns else {}
        epath = _entry_price_path(
            getattr(pos, "events", None) or [], pre_map, pos.buy_date, pos.buy_price, dates
        )
        for i, (td, bar) in enumerate(zip(dates, bars.to_dict("records"))):
            hd = dpos[td] - buy_p + 1 if buy_p is not None else i + 1
            rem = sell_p - dpos[td] if sell_p is not None else len(dates) - 1 - i
            if not is_pos and rem <= lookahead:
                continue
            ep = epath[td]
            h = Holding(pos.symbol, 100, pos.buy_date, ep, ep * 100, holding_days=hd)
            st = compute_state_features(spec.state_features, bar, h)
            samples.append({"label": int(is_pos and 1 <= rem <= lookahead), "trade_date": td,
                            **{n: assemble_feature_value(st, bar, n)[0] for n in feat_cols}})
    return pd.DataFrame(samples)
