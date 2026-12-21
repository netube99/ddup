"""Example 0: bare_bones — minimal runnable factor-rotation strategy."""

from btcore.strategy import Strategy
from btcore.strategy_tools import bars_to_df, eval_factor_specs


class BareBones(Strategy):
    """Hold the top_k highest-scoring symbols each trading day."""

    def on_start(self, provider, first_date: str, end_date: str | None = None) -> None:
        super().on_start(provider, first_date, end_date)
        self._top_k = int(self.config.get("top_k", 5))

    def select(self, bars, account_snapshot, provider) -> dict:
        if not bars:
            return {"buy": [], "sell": []}
        date_str = next(iter(bars.values())).get("trade_date", "")
        df = bars_to_df(self.filter_bars(bars, date_str))
        _, score = eval_factor_specs(df, self.FACTOR_SPECS)
        target = set(score.sort_values(ascending=False).head(self._top_k).index)
        current = set(account_snapshot.holdings.keys())
        return {"buy": sorted(target - current), "sell": sorted(current - target)}
