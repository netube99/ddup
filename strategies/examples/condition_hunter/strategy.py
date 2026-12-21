"""Example 3: condition_hunter — buy conditions and custom condition handlers."""

from btcore.match.conditions import register_buy_condition_handler, register_condition_handler
from btcore.strategy import Strategy
from btcore.strategy_tools import bars_to_df, eval_factor_specs


def _dynamic_stop_handler(holding, cond, bar):
    width = max(0.03, min(0.10, cond.get("vol_ratio", 0.05) * 0.02))
    stop = holding.entry_price * (1 - width)
    if bar["open"] <= stop:
        return (True, bar["open"], {"width": round(width, 4), "trigger": "open"})
    if bar["low"] <= stop:
        return (True, stop, {"width": round(width, 4), "trigger": "intraday"})
    return (False, 0.0, {})


def _vwap_buy_handler(order, bar):
    h, lo, c = bar.get("high"), bar.get("low"), bar.get("close")
    if not all([h, lo, c]):
        return (False, 0.0, {})
    vwap = (h + lo + c) / 3
    if bar["open"] <= vwap:
        return (True, bar["open"], {"vwap": round(vwap, 2)})
    if bar["low"] <= vwap:
        return (True, vwap, {"vwap": round(vwap, 2)})
    return (False, 0.0, {})


class ConditionHunter(Strategy):
    """Factor rotation with conditional entry hunting and custom handlers."""

    REQUIRED_FIELDS: list[str] = ["turnover_rate"]

    def on_start(self, provider, first_date: str, end_date: str | None = None) -> None:
        register_condition_handler("DYNAMIC_STOP", _dynamic_stop_handler)
        register_buy_condition_handler("VWAP_BUY", _vwap_buy_handler)
        super().on_start(provider, first_date, end_date)
        self._top_k = int(self.config.get("top_k", 5))
        self._hunt_count = int(self.config.get("hunt_count", 3))
        self._watchlist: dict[str, float] = {}
        self._breakout_symbols: list[str] = []

    def on_tick(self, bars, snapshot, provider) -> dict | None:
        super().on_tick(bars, snapshot, provider)
        orders, self._breakout_symbols = [], []
        for sym, ref in list(self._watchlist.items()):
            if sym not in snapshot.holdings and (bar := bars.get(sym)):
                if bar.get("high", 0) >= ref * 1.03:
                    orders.append({"symbol": sym, "type": "BREAKOUT_BUY",
                                   "price": round(ref * 1.03, 2),
                                   "value": snapshot.total_value * 0.02})
                    self._breakout_symbols.append(sym)
                    del self._watchlist[sym]
        return {"buy_conditions": orders} if orders else None

    def select(self, bars, account_snapshot, provider) -> dict:
        if not bars:
            return {"buy": [], "sell": []}
        filtered = self.filter_bars(bars, next(iter(bars.values())).get("trade_date", ""))
        _, score = eval_factor_specs(bars_to_df(filtered), self.FACTOR_SPECS)
        ranked = score.sort_values(ascending=False)
        target, current = set(ranked.head(self._top_k).index), set(account_snapshot.holdings)
        sell_list = sorted(current - target)
        buy_list = [s for s in sorted(target - current) if s not in self._breakout_symbols]

        size = account_snapshot.total_value * 0.02
        cands = ranked.iloc[self._top_k:self._top_k + self._hunt_count]
        buy_conds, watch = [], {}
        for i, sym in enumerate(cands.index):
            if sym in sell_list or (close := filtered.get(sym, {}).get("close", 0) or 0) <= 0:
                continue
            watch[sym] = close
            kinds = (("LIMIT_BUY", 0.98), ("VWAP_BUY", 0.99)) + ((("BREAKOUT_BUY", 1.02),) if i == 0
                                                                else ())
            buy_conds += [{"symbol": sym, "type": k, "price": round(close * m, 2), "value": size}
                          for k, m in kinds]
        self._watchlist = watch
        return {"buy": buy_list, "sell": sell_list, "buy_conditions": buy_conds}

    def calc_conditions(self, symbol, entry_price, bar, holding_days) -> list[dict]:
        conds = [c for c in self._cond.calc(symbol, entry_price, bar, holding_days)
                 if c.get("type") != "STOP_LOSS"]
        tr = min(bar.get("turnover_rate", 0) or 0, 0.10)
        vol = abs(bar.get("pct_chg", 0) or 0) * (1 + tr * 10)
        return conds + [{"symbol": symbol, "type": "DYNAMIC_STOP",
                         "price": None, "vol_ratio": min(vol, 0.15)}]
