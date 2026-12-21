"""Example 5: self_managed_rank — rank-threshold exits with per-position min hold days."""

from btcore.strategy import Strategy
from btcore.strategy_tools import bars_to_df, eval_factor_specs


class SelfManagedRank(Strategy):
    """Exit held positions individually when rank drops and min hold days are met."""

    def on_start(self, provider, first_date: str, end_date: str | None = None) -> None:
        super().on_start(provider, first_date, end_date)
        self._top_k = int(self.config.get("top_k", 5))
        self._min_hold_days = int(self.config.get("min_hold_days", 15))
        self._sell_rank_mult = float(self.config.get("sell_rank_mult", 2.0))

    def select(self, bars, account_snapshot, provider) -> dict:
        if not bars:
            return {"buy": [], "sell": []}
        date_str = next(iter(bars.values())).get("trade_date", "")
        df = bars_to_df(self.filter_bars(bars, date_str))
        current = set(account_snapshot.holdings.keys())
        if df.empty:
            return {"buy": [], "sell": sorted(current)}

        _, score = eval_factor_specs(df, self.FACTOR_SPECS)
        sorted_score = score.sort_values(ascending=False)
        threshold = int(self._top_k * self._sell_rank_mult)
        sell_list = [
            sym for sym in current
            if sym not in sorted_score.index or (
                sorted_score.index.get_loc(sym) + 1 > threshold
                and account_snapshot.holdings[sym].holding_days - 1 >= self._min_hold_days
            )
        ]
        slots = self._top_k - (len(current) - len(sell_list))
        held_keep = current - set(sell_list)
        buy_list = [s for s in sorted_score.index if s not in held_keep][:max(0, slots)]
        return {"buy": buy_list, "sell": sell_list}
