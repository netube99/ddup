"""Example 2: target_allocator — target_value allocation and time-gated rebalancing."""

from btcore.strategy import Strategy
from btcore.strategy_tools import bars_to_df, eval_factor_specs


class TargetAllocator(Strategy):
    """Allocate target market value proportional to factor score on rebalance days."""

    def on_start(self, provider, first_date: str, end_date: str | None = None) -> None:
        super().on_start(provider, first_date, end_date)
        self._top_k = int(self.config.get("top_k", 8))
        self._rebalance_interval = int(self.config.get("rebalance_interval", 5))
        self._days_since_rebalance = self._rebalance_interval

    def select(self, bars, account_snapshot, provider) -> dict:
        if not bars:
            return {"buy": [], "sell": [], "target_value": {}}
        self._days_since_rebalance += 1
        if self._days_since_rebalance < self._rebalance_interval:
            return {"buy": [], "sell": [], "target_value": {}}
        self._days_since_rebalance = 0

        date_str = next(iter(bars.values())).get("trade_date", "")
        df = bars_to_df(self.filter_bars(bars, date_str))
        _, score = eval_factor_specs(df, self.FACTOR_SPECS)
        sorted_score = score.sort_values(ascending=False)
        top = sorted_score.head(self._top_k)
        near_top = set(sorted_score.head(int(self._top_k * 1.5)).index)
        allocable = account_snapshot.total_value * 0.95

        target_value: dict[str, float] = {}
        for sym, h in account_snapshot.holdings.items():
            if sym not in top.index:
                target_value[sym] = (
                    h.last_price * h.shares * 0.5 if (sym in near_top and h.shares >= 200) else 0.0
                )
        raw_w = top.clip(lower=0)
        if (w_sum := raw_w.sum()) > 0:
            for sym in top.index:
                target_value[sym] = float(allocable * raw_w[sym] / w_sum)
        return {"buy": [], "sell": [], "target_value": target_value}
