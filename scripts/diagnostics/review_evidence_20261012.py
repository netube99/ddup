"""One-off diagnostic reproduction and independent result shadow rebuild."""
import argparse
import json
import math
import os
import sys
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

def reproduce() -> dict:
    from btcore.backend import DataBackend
    from btcore.costs import make_costs_fn
    from btcore.engine import Engine
    from btcore.match.manual import manual_buy
    from btcore.provider import DataProvider
    from btcore.slippage import apply_slippage
    from btcore.strategy import Strategy
    from btcore.types import Account

    sym = "000001.SZ"
    bar = dict(open=10.99, close=10.99, high=11.0, low=10.8, pre_close=10.0,
               vol=10000.0, up_limit=11.0, down_limit=9.0, trade_date="20240603")
    trades = manual_buy(Account(cash=10000.0, initial_capital=10000.0, slippage_ticks=2),
                        {sym: bar}, [sym], 1, lambda *a: (11.0, 9.0),
                        make_costs_fn({}), apply_slippage)

    class Backend(DataBackend):
        def query_bars(self, symbols, start, end, columns=None):
            rows = [dict(trade_date=d, symbol=sym, open=10.0, close=10.0, high=10.0, low=10.0,
                         pre_close=10.0, adj_factor=1.0, vol=10000.0, up_limit=11.0, down_limit=9.0)
                    for d in ("20240531", "20240603", "20240605") if start <= d <= end]
            return pd.DataFrame(rows).set_index(["trade_date", "symbol"])
        def get_calendar(self, start, end):
            return [d for d in ("20240531", "20240603", "20240604", "20240605")
                    if start <= d <= end]
        def get_dividends_on_date(self, date_str):
            return {sym: {"cash_div": 0.5, "stk_div": 0.0}} if date_str == "20240604" else {}

    class Probe(Strategy):
        def __init__(self, sell=False):
            super().__init__({"initial_capital": 10000.0, "max_positions": 10, "slippage_ticks": 0})
            self.sell = sell
        def select(self, bars, snapshot, provider):
            d = provider.get_as_of()
            return {"buy": [sym] if d == "20240531" else [],
                    "sell": [sym] if self.sell and d == "20240603" else []}
        def calc_conditions(self, symbol, entry_price, bar, holding_days): return []

    _run = lambda sell=False: Engine(Probe(sell), DataProvider(Backend()), db_path=":memory:").run(  # noqa: E731
        "20240603", "20240605")
    hold_res, sell_res = _run(), _run(True)
    bought = int(hold_res["trade_log"].query("side == 'BUY'")["shares"].sum())
    act_div = float(hold_res["trade_log"].query("side == 'DIV'")["net_amount"].sum())
    return {
        "F-MAT-02": {"actual_price": trades[0].price if trades else None, "up_limit": 11.0,
                     "order_rejected": not trades,
                     "within_limit": all(t.price <= 11.0 for t in trades)},
        "F-ENG-02": {"shares": bought, "expected_dividend": bought * 0.4,
                     "actual_dividend": act_div, "cash_delta": act_div - bought * 0.4,
                     "settled_dates": hold_res["account_daily"]["date"].tolist(),
                     "stale_sell_dates": sell_res["trade_log"].query(
                         "side == 'SELL'")["date"].tolist(), "expected_stale_sell_dates": []},
    }

def shadow(result_path: str, market_path: str) -> dict:
    """Rebuild equity and fees independently from result DB and market DB."""
    with duckdb.connect(result_path, read_only=True) as conn:
        cap, cfg_s, st_s = conn.execute(
            "SELECT initial_capital, config_json, stats_json FROM runs WHERE run_id=1").fetchone()
        events = conn.execute(
            "SELECT * FROM trade_log WHERE run_id=1 ORDER BY date, "
            "CASE side WHEN 'DIV' THEN 0 WHEN 'STK_DIV' THEN 1 ELSE 2 END, id").df()
        daily = conn.execute("SELECT * FROM account_daily WHERE run_id=1 ORDER BY date").df()
    cfg, stats = json.loads(cfg_s), json.loads(st_s)
    params = [daily.iloc[0]["date"], daily.iloc[-1]["date"], events["symbol"].unique().tolist()]
    with duckdb.connect(market_path, read_only=True) as mkt:
        prices = mkt.execute(
            "SELECT trade_date, ts_code, open, close FROM stk_factor_pro "
            "WHERE trade_date BETWEEN ? AND ? AND ts_code IN (SELECT unnest(?))", params).fetchall()
        dividends = mkt.execute(
            "SELECT ex_date, ts_code, cash_div FROM dividend WHERE div_proc='实施' "
            "AND ex_date BETWEEN ? AND ? AND ts_code IN (SELECT unnest(?))", params).fetchall()
    closes = {(d, s): float(c) for d, s, _, c in prices if c is not None}
    opens = {(d, s): float(o) for d, s, o, c in prices if c is not None}
    divs: dict[tuple[str, str], set] = {}
    for d, s, amt in dividends:
        divs.setdefault((d, s), set()).add(amt)
    cash, shares, last, entries = cap, {}, {}, {}
    errs: dict[str, list[float]] = {k: [] for k in ("cash", "val", "fee", "net", "div", "px")}
    by_day = events.groupby("date")
    for row in daily.to_dict("records"):
        dt = row["date"]
        for ev in by_day.get_group(dt).to_dict("records") if dt in by_day.groups else ():
            s, side = ev["symbol"], ev["side"]
            cash += ev["net_amount"]
            if side == "STK_DIV":
                shares[s] = int(ev["shares"])
            elif side == "DIV":
                assert len(raw := divs[(dt, s)]) == 1
                days = (date.fromisoformat(dt) - date.fromisoformat(entries[s])).days
                tax = 0.2 if days <= 30 else 0.1 if days <= 365 else 0.0
                errs["div"].append(abs(shares[s] * next(iter(raw)) * (1 - tax) - ev["net_amount"]))
            else:
                val, is_buy = ev["price"] * ev["shares"], side == "BUY"
                c_rate, c_min = cfg.get("commission_rate", 0.00015), cfg.get("min_commission", 5.0)
                comm, xfer = max(val * c_rate, c_min), val * cfg.get("transfer_fee_rate", 0.00001)
                stamp = 0.0 if is_buy else val * cfg.get("stamp_tax_rate", 0.0005)
                errs["fee"] += [abs(comm - ev["commission"]), abs(xfer - ev["transfer_fee"]),
                                abs(stamp - ev["stamp_tax"])]
                net = -(val + comm + xfer) if is_buy else val - comm - xfer - stamp
                errs["net"].append(abs(net - ev["net_amount"]))
                shares[s] = shares.get(s, 0) + (1 if is_buy else -1) * int(ev["shares"])
                assert shares[s] >= 0
                if is_buy:
                    entries.setdefault(s, dt)
                if ev["trigger"] == "MANUAL":
                    px = round(opens[(dt, s)] + (1 if is_buy else -1) * 0.01
                               * cfg.get("slippage_ticks", 0), 2)
                    errs["px"].append(abs(px - ev["price"]))
                last[s] = ev["price"]
        for s, n in shares.items():
            if n and (dt, s) in closes:
                last[s] = closes[dt, s]
        value = cash + sum(n * last[s] for s, n in shares.items() if n)
        errs["cash"].append(abs(cash - row["cash"]))
        errs["val"].append(abs(value - row["total_value"]))
        assert cash >= -1e-6 and sum(n > 0 for n in shares.values()) == row["n_holdings"]
    peak, dd = cap, 0.0
    for v in [cap, *daily["total_value"].tolist()]:
        peak, dd = max(peak, v), max(dd, 1.0 - v / max(peak, v))
    out = {
        "days": len(daily), "events": len(events), "dividend_events": len(errs["div"]),
        "return_error": abs(value / cap - 1.0 - stats["total_return"]),
        "drawdown_error": abs(dd - stats["max_drawdown"]),
        **{f"max_{n}_error": max(errs[k], default=0.0) for k, n in (
            ("cash", "cash"), ("val", "value"), ("fee", "fee"),
            ("net", "net"), ("div", "dividend"), ("px", "manual_price"))},
    }
    assert all(math.isfinite(out[k]) and out[k] < 1e-6 for k in out if k.endswith("error"))
    return out

def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--result")
    p.add_argument("--market", default=os.environ.get(
        "DDUP_MARKET_DB", "/home/netube/aiwork/tushare_db/data/market.duckdb"))
    args = p.parse_args()
    out = {"reproduction": reproduce()}
    if args.result:
        out["real_window_shadow"] = shadow(args.result, args.market)
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0

if __name__ == "__main__":
    sys.exit(main())
