"""Example 4: multi_model — multi-model voting, regime machine, and universe separation."""

from datetime import date, timedelta

from btcore.filters import INDEX_LOOKBACK_DAYS
from btcore.match.conditions import register_condition_handler
from btcore.strategy import Strategy
from btcore.strategy_tools import bars_to_df, eval_factor_specs

_SPECS = {
    "mom": [{"name": "mom20_z", "weight": 1.0, "ascending": False},
            {"name": "up_days20", "weight": 0.5, "ascending": False}],
    "rev": [{"name": "mom5_rev", "weight": 1.0, "ascending": True},
            {"name": "near_low20", "weight": 1.0, "ascending": True},
            {"name": "bias5", "weight": 0.5, "ascending": True}],
    "qual": [{"name": "vol5_z", "weight": 1.0, "ascending": True},
             {"name": "channel20", "weight": 0.5, "ascending": True},
             {"name": "idiosyncratic_vol", "weight": 0.5, "ascending": True}],
}
_CD_TRIGGERS = ("STOP_LOSS", "TAKE_PROFIT", "TRAILING_TP", "DYNAMIC_STOP", "TIME_STOP")


def _dynamic_stop(holding, cond, bar):
    width = max(0.03, min(0.10, cond.get("vol_ratio", 0.05) * 0.02))
    stop = holding.entry_price * (1 - width)
    if bar["open"] <= stop:
        return (True, bar["open"], {"width": round(width, 4)})
    if bar["low"] <= stop:
        return (True, stop, {"width": round(width, 4)})
    return (False, 0.0, {})


def _time_stop(holding, cond, bar):
    if holding.holding_days >= cond.get("max_days", 60):
        return (True, bar["open"], {"days": holding.holding_days})
    return (False, 0.0, {})


def _index_universe(provider, code: str, start: str, end: str) -> list[str] | None:
    if not hasattr(provider.backend, "get_index_members"):
        return None
    lb = (date.fromisoformat(start) - timedelta(days=INDEX_LOOKBACK_DAYS)).strftime("%Y%m%d")
    snaps = provider.backend.get_index_members([code], lb, end)
    return sorted(set().union(*snaps.values())) if snaps else None


class MultiModel(Strategy):
    """Multi-model voting with breadth regime machine and separate factor universe."""

    REQUIRED_FIELDS: list[str] = ["turnover_rate"]
    BULL, BEAR, NEUTRAL = "bull", "bear", "neutral"
    MODE_WEIGHTS = {
        "bull": (0.55, 0.15, 0.30), "neutral": (0.35, 0.30, 0.35), "bear": (0.20, 0.50, 0.30),
    }

    def get_universe(self, provider, start: str, end: str) -> list[str] | None:
        return _index_universe(provider, "000300.SH", start, end)

    def get_factor_universe(self, provider, start: str, end: str) -> list[str] | None:
        return _index_universe(provider, "000906.SH", start, end)

    def on_start(self, provider, first_date: str, end_date: str | None = None) -> None:
        register_condition_handler("DYNAMIC_STOP", _dynamic_stop)
        register_condition_handler("TIME_STOP", _time_stop)
        super().on_start(provider, first_date, end_date)
        self._top_k = int(self.config.get("top_k", 8))
        self._cooldown_days = int(self.config.get("cooldown_days", 3))
        self._confirm_days = int(self.config.get("mode_confirm_days", 5))
        self._rebalance_interval = int(self.config.get("rebalance_interval", 5))
        self._days_since_rebalance = self._rebalance_interval
        self._mode, self._mode_counter = self.NEUTRAL, 0
        self._cooldown: dict[str, int] = {}
        self._entry_price: dict[str, float] = {}
        self._holding_high: dict[str, float] = {}

    def on_fills(self, trades, provider):
        for t in trades:
            if t.side == "BUY":
                self._entry_price[t.symbol] = self._holding_high[t.symbol] = t.price
            elif t.side == "SELL":
                if t.trigger in _CD_TRIGGERS:
                    self._cooldown[t.symbol] = self._cooldown_days
                self._entry_price.pop(t.symbol, None)
                self._holding_high.pop(t.symbol, None)

    def on_tick(self, bars, snapshot, provider) -> None:
        if not bars:
            return
        self._cooldown = {s: d - 1 for s, d in self._cooldown.items() if d - 1 >= 0}
        for sym in snapshot.holdings:
            hi = bars.get(sym, {}).get("high_hfq", bars.get(sym, {}).get("high", 0))
            self._holding_high[sym] = max(self._holding_high.get(sym, 0), hi)
        sample = next(iter(bars.values()))
        br, up = sample.get("mkt_breadth20"), sample.get("mkt_up_ratio")
        if br is not None and up is not None:
            tgt = (self.BULL if br > 0.65 and up > 0.55
                   else self.BEAR if br < 0.35 and up < 0.45 else self.NEUTRAL)
            self._mode_counter = 0 if tgt == self._mode else self._mode_counter + 1
            if self._mode_counter >= self._confirm_days:
                self._mode, self._mode_counter = tgt, 0
        super().on_tick(bars, snapshot, provider)

    def select(self, bars, account_snapshot, provider) -> dict:
        if not bars:
            return {"buy": [], "sell": []}
        self._days_since_rebalance += 1
        if self._days_since_rebalance < self._rebalance_interval:
            return {"buy": [], "sell": []}
        self._days_since_rebalance = 0
        df = bars_to_df(self.filter_bars(bars, next(iter(bars.values())).get("trade_date", "")))
        scores = [eval_factor_specs(df, _SPECS[k])[1] for k in ("mom", "rev", "qual")]
        comp = sum(s * w for s, w in zip(scores, self.MODE_WEIGHTS[self._mode]))
        eff_k = max(2, self._top_k // 2) if self._mode == self.BEAR else self._top_k
        ranked = comp[~comp.index.isin(self._cooldown)].sort_values(ascending=False)
        target, current = set(ranked.head(eff_k).index), set(account_snapshot.holdings)
        buy_list, sell_list = sorted(target - current), sorted(current - target)
        buy_weights = None
        if buy_list and (total := (raw := ranked.loc[buy_list].clip(lower=0)).sum()) > 0:
            buy_weights = {s: float(raw[s] / total * 0.9) for s in buy_list}
        return {"buy": buy_list, "sell": sell_list, "buy_weights": buy_weights}

    def calc_conditions(self, symbol, entry_price, bar, holding_days) -> list[dict]:
        conds = self._cond.calc(symbol, entry_price, bar, holding_days)
        tr = min(bar.get("turnover_rate", 0) or 0, 0.10)
        vol = abs(bar.get("pct_chg", 0) or 0) * (1 + tr * 10)
        conds += [{"type": "DYNAMIC_STOP", "price": None, "vol_ratio": min(vol, 0.15)},
                  {"type": "TIME_STOP", "price": None, "max_days": 60}]
        if holding_days <= 3:
            for c in conds:
                if c.get("type") == "STOP_LOSS":
                    c["price"] = entry_price * 0.97
            conds = [c for c in conds if c.get("type") != "TAKE_PROFIT"]
        return conds
