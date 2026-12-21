"""Fill notification tests: snapshot.trades and optional on_fills hook."""

from btcore.engine import Engine
from btcore.provider import DataProvider
from tests.conftest import MockDataBackend

START, END = "20240603", "20240610"


class _BaseHookless:
    def __init__(self, config=None, stop_mult=None):
        self.config = config or {"slippage_ticks": 0, "max_positions": 1}
        self._stop_mult = stop_mult

    def on_start(self, provider, first_date, end_date=None): pass
    def get_universe(self, provider, start, end): return None
    def get_factor_universe(self, provider, start, end): return None

    def select(self, bars, snapshot, provider):
        cands = [s for s in bars if s not in snapshot.holdings]
        return {"buy": [cands[0]], "sell": []} if not snapshot.holdings and cands else {
            "buy": [], "sell": []}

    def calc_conditions(self, symbol, entry_price, bar, holding_days):
        if not self._stop_mult:
            return []
        return [{"type": "STOP_LOSS", "price": entry_price * self._stop_mult}]


class FillRecorder(_BaseHookless):
    def __init__(self, config=None):
        super().__init__(config or {"slippage_ticks": 2, "max_positions": 1}, stop_mult=1.5)
        self.events, self.fills_log, self.snapshot_trades_log = [], [], []

    def on_fills(self, trades, provider):
        self.events.append("fills")
        self.fills_log.append(list(trades))

    def select(self, bars, snapshot, provider):
        self.events.append("select")
        self.snapshot_trades_log.append(list(snapshot.trades))
        return super().select(bars, snapshot, provider)


def _run(strategy) -> dict:
    return Engine(strategy, DataProvider(MockDataBackend()), initial_capital=1_000_000,
                  db_path=":memory:", max_positions=2).run(START, END)


def test_on_fills_called_before_select_each_day():
    s = FillRecorder()
    _run(s)
    assert len(s.fills_log) == len(s.snapshot_trades_log) > 0
    assert all(p == ("fills", "select") for p in zip(s.events[::2], s.events[1::2], strict=True))


def test_pre_run_fills_empty_then_condition_fills_visible():
    s = FillRecorder()
    _run(s)
    assert s.fills_log[0] == []
    assert {"MANUAL", "STOP_LOSS"} <= {t.trigger for f in s.fills_log[1:] for t in f}
    for fills, snap_trades in zip(s.fills_log, s.snapshot_trades_log, strict=True):
        assert [(t.symbol, t.side, t.trigger, t.price) for t in fills] == [
            (t.symbol, t.side, t.trigger, t.price) for t in snap_trades]


def test_condition_fill_has_price_and_reason():
    s = FillRecorder()
    _run(s)
    stop_fills = [t for f in s.fills_log for t in f if t.trigger == "STOP_LOSS"]
    assert stop_fills and all(t.side == "SELL" and t.price > 0 and t.shares > 0 and t.net_amount > 0
                              for t in stop_fills)


def test_manual_buy_fill_price_includes_slippage():
    no_slip, slipped = FillRecorder({"slippage_ticks": 0, "max_positions": 1}), FillRecorder()
    _run(no_slip)
    _run(slipped)
    p0 = next(t for f in no_slip.fills_log for t in f if t.side == "BUY").price
    p2 = next(t for f in slipped.fills_log for t in f if t.side == "BUY").price
    assert p2 > p0


def test_strategy_without_on_fills_still_runs():
    res = _run(_BaseHookless())
    assert len(res["account_daily"]) > 0 and len(res["trade_log"]) > 0
