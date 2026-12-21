"""DataProvider 本地切片与模拟日钳制。"""

import pandas as pd

from btcore.provider import DataProvider
from tests.conftest import MockDataBackend


def _provider(backend=None, bench=None):
    p = DataProvider(backend or MockDataBackend())
    if bench is not None:
        p.benchmark = bench
    return p


class _CustomBenchBackend(MockDataBackend):
    def __init__(self, mode: str):
        super().__init__()
        self._mode = mode
        if mode == "close":
            self._benchmark = self._benchmark.rename(columns={"hfq_close": "close"})

    def get_benchmark_bars(self, code: str = "000300.SH", start: str = "", end: str = ""):
        bm = self._benchmark.copy()
        if start:
            bm = bm[bm["trade_date"] >= start]
        if end:
            bm = bm[bm["trade_date"] <= end]
        bm = bm.assign(trade_date=pd.to_datetime(bm["trade_date"])).set_index("trade_date")
        return bm[["close"]] if self._mode == "close" else bm.assign(dummy=1.0)[["dummy"]]


def test_attached_slice_and_sql_fallback():
    backend = MockDataBackend()
    p = _provider(backend)
    bars = backend.query_bars(None, "20240603", "20240701").copy().sort_index()
    bars["close"] = -1.0
    p.attach_bars(bars)
    sym = bars.index.get_level_values("symbol").unique()[0]
    hist = p.get_historical_bars([sym], "20240610", lookback_days=7)
    assert not hist.empty and (hist["close"] == -1.0).all()
    assert set(hist.index.get_level_values("symbol")) == {sym}
    assert hist.index.get_level_values("trade_date").max() < "20240610"
    fb = _provider().get_historical_bars(["000001.SZ"], "20240610", lookback_days=7)
    assert not fb.empty and fb.index.get_level_values("trade_date").max() < "20240610"


def test_as_of_clamps_all_queries():
    backend = MockDataBackend()
    p = _provider(backend)
    p.attach_bars(backend.query_bars(None, "20240603", "20240701").sort_index())
    full_cal = p.get_calendar("20240603", "20240630")
    assert max(full_cal) > "20240606" and p.get_dividends_on_date("20240613")
    eng_full = p.get_engine_bars(None, "20240630")
    assert eng_full.index.get_level_values("trade_date").max() > "20240606"

    p.set_as_of("20240610")
    ds = p.get_historical_bars(None, "20991231", lookback_days=365).index.get_level_values(
        "trade_date")
    assert ds.max() < "20240610" and ds.min() >= "20240603"

    p.set_as_of("20240606")
    cal = p.get_calendar("20240603", "20240630")
    assert cal and max(cal) <= "20240606" and cal == [d for d in full_cal if d <= "20240606"]
    assert p.get_dividends_on_date("20240613") == {}
    assert p.get_dividends_on_date("20240606") == backend.get_dividends_on_date("20240606")
    eng = p.get_engine_bars(None, "20240630")
    assert not eng.empty and eng.index.get_level_values("trade_date").max() <= "20240606"


def test_benchmark_trend_and_returns_fallback():
    trend = _provider(bench="000300.SH").get_benchmark_trend("20240701", window=30)
    assert isinstance(trend, float) and -1.0 <= trend <= 1.0
    assert _provider().get_benchmark_trend("20240701", window=30) is None
    rets = _provider(_CustomBenchBackend("close"), "000300.SH").get_benchmark_returns("20240701")
    assert rets is not None and not rets.empty and "20240604" in set(rets.index)
    assert _provider(_CustomBenchBackend("none"), "000300.SH").get_benchmark_returns(
        "20240701") is None
