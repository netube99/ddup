"""Shared helpers for invariant tests: manual-step engine fixture and buy-only strategy."""
from contextlib import closing

import pytest

from btcore.database import init_backtest_db
from btcore.engine import Engine
from btcore.provider import DataProvider
from tests.conftest import MockDataBackend


class AccumulateBuyStrategy:
    """Buys up to max_positions unheld symbols per day; never sells."""

    def __init__(self, config=None, select_fn=None):
        self.config = config or {"slippage_ticks": 0, "max_positions": 5, "top_k": 30}
        self._select_fn = select_fn

    def on_start(self, provider, first_date, end_date=None): pass
    def calc_conditions(self, symbol, entry_price, bar, holding_days): return []

    def select(self, bars, snapshot, provider):
        if not bars:
            return {"buy": [], "sell": []}
        if self._select_fn is not None:
            return self._select_fn(bars, snapshot)
        cands = [s for s in bars if s not in snapshot.holdings]
        return {"buy": cands[:self.config["max_positions"]], "sell": []}


def run_steps(engine, calendar, on_day=None):
    """Run compute_pending + engine.step over calendar with an in-memory DB."""
    engine.compute_pending(calendar[0])
    with closing(init_backtest_db(":memory:")) as conn:
        for today in calendar:
            if today in engine.bars_by_date:
                engine.step(today, engine.bars_by_date[today], conn)
                on_day and on_day(today, engine)


@pytest.fixture
def make_engine():
    """Return (engine, calendar) preloaded and ready for manual step() calls."""
    def _make(strategy, calendar_end, initial_capital=1_000_000, max_positions=10):
        prov = DataProvider(MockDataBackend())
        bars_df = prov.get_engine_bars(None, "20240701").sort_index()
        cal = prov.get_calendar("20240603", calendar_end)
        eng = Engine(strategy, prov, initial_capital=initial_capital,
                     db_path=":memory:", max_positions=max_positions)
        eng.bars_df = bars_df
        eng.bars_by_date = {d: g.droplevel("trade_date")
                            for d, g in bars_df.groupby(level="trade_date", sort=False)}
        strategy.on_start(prov, cal[0])
        return eng, cal
    return _make
