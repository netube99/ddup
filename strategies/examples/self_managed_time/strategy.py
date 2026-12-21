"""Example 6: self_managed_time — time-gated rebalancing with emergency sells."""

from btcore.strategy import Strategy
from btcore.strategy_tools import bars_to_df, eval_factor_specs


class SelfManagedTime(Strategy):
    """Full rotation on rebalance days; emergency sell checks on other days."""

    def on_start(self, provider, first_date: str, end_date: str | None = None) -> None:
        super().on_start(provider, first_date, end_date)
        self._top_k = int(self.config.get("top_k", 5))
        self._rebalance_interval = int(self.config.get("rebalance_interval", 22))
        self._emergency_sell_threshold = float(self.config.get("emergency_sell_threshold", -0.09))
        self._cooldown: dict[str, int] = {}
        self._days_since_rebalance = self._rebalance_interval

    def on_fills(self, trades, provider):
        for t in trades:
            if t.side == "SELL" and t.trigger in ("STOP_LOSS", "TAKE_PROFIT", "TRAILING_TP"):
                self._cooldown[t.symbol] = 20 if t.trigger == "STOP_LOSS" else 10

    def on_tick(self, bars, snapshot, provider) -> None:
        if not bars:
            return
        self._cooldown = {s: d - 1 for s, d in self._cooldown.items() if d - 1 >= 0}
        super().on_tick(bars, snapshot, provider)

    def select(self, bars, account_snapshot, provider) -> dict:
        if not bars:
            return {"buy": [], "sell": []}
        date_str = next(iter(bars.values())).get("trade_date", "")
        filtered = self.filter_bars(bars, date_str)
        current = set(account_snapshot.holdings.keys())

        self._days_since_rebalance += 1
        if self._days_since_rebalance < self._rebalance_interval:
            sells = [
                sym for sym in current
                if isinstance((pct := filtered.get(sym, {}).get("pct_chg")), (int, float))
                and pct <= self._emergency_sell_threshold
            ]
            return {"buy": [], "sell": sells}

        self._days_since_rebalance = 0
        df = bars_to_df(filtered)
        if df.empty:
            return {"buy": [], "sell": sorted(current)}
        _, score = eval_factor_specs(df, self.FACTOR_SPECS)
        target = set(score[~score.index.isin(self._cooldown)].sort_values(ascending=False)
                     .head(self._top_k).index)
        return {"buy": sorted(target - current), "sell": sorted(current - target)}
