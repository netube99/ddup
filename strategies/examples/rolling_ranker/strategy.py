"""Example 1: rolling_ranker — factor rotation with cooldown, buy_weights, and adaptive stops."""

from btcore.strategy import Strategy
from btcore.strategy_tools import bars_to_df, eval_factor_specs


class RollingRanker(Strategy):
    """Hold top_k scored symbols with cooldown after conditional exits."""

    REQUIRED_FIELDS: list[str] = []

    def on_start(self, provider, first_date: str, end_date: str | None = None) -> None:
        super().on_start(provider, first_date, end_date)
        self._top_k = int(self.config.get("top_k", 5))
        self._cooldown_days = int(self.config.get("cooldown_days", 3))
        self._cooldown: dict[str, int] = {}

    def on_fills(self, trades, provider):
        for t in trades:
            if t.side == "SELL" and t.trigger in ("STOP_LOSS", "TAKE_PROFIT", "TRAILING_TP"):
                self._cooldown[t.symbol] = self._cooldown_days

    def on_tick(self, bars, snapshot, provider) -> None:
        if not bars:
            return
        self._cooldown = {s: d - 1 for s, d in self._cooldown.items() if d - 1 >= 0}
        super().on_tick(bars, snapshot, provider)

    def select(self, bars, account_snapshot, provider) -> dict:
        if not bars:
            return {"buy": [], "sell": []}
        date_str = next(iter(bars.values())).get("trade_date", "")
        df = bars_to_df(self.filter_bars(bars, date_str))
        _, score = eval_factor_specs(df, self.FACTOR_SPECS)
        sorted_score = score[~score.index.isin(self._cooldown)].sort_values(ascending=False)
        target = set(sorted_score.head(self._top_k).index)
        current = set(account_snapshot.holdings.keys())
        buy_list, sell_list = sorted(target - current), sorted(current - target)

        buy_weights = None
        if buy_list:
            # Normalize over full target set so rotating positions keep target weights
            raw = sorted_score.loc[sorted(target)].clip(lower=0)
            if (total := raw.sum()) > 0:
                buy_weights = {sym: float(raw[sym] / total * 0.9) for sym in buy_list}
        return {"buy": buy_list, "sell": sell_list, "buy_weights": buy_weights}

    def calc_conditions(self, symbol, entry_price, bar, holding_days) -> list[dict]:
        conds = self._cond.calc(symbol, entry_price, bar, holding_days)
        for c in conds:
            if c.get("type") == "STOP_LOSS":
                if holding_days <= 3:
                    c["price"] = entry_price * 0.97
                elif holding_days > 30:
                    c["price"] = entry_price * 0.85
        if holding_days <= 3:
            conds = [c for c in conds if c.get("type") != "TAKE_PROFIT"]
        return conds
