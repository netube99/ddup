"""前视防护门面：引擎和策略只经本层获取 bar、日历、分红与基准数据。"""

from datetime import date, timedelta

import pandas as pd

from btcore.backend import DataBackend
from btcore.types import benchmark_price_column  # noqa: F401


def _shift_days(date_str: str, days: int) -> str:
    return (date.fromisoformat(date_str) - timedelta(days=days)).strftime("%Y%m%d")


class DataProvider:
    """带 as_of 锚点钳制的数据门面（历史与基准查询严格排除锚点当日）。"""

    def __init__(self, backend: DataBackend):
        self.backend = backend
        self.benchmark: str | None = None
        self._prev_day_cache: dict[str, str | None] = {}
        self._bars_df: pd.DataFrame | None = None
        self._as_of_date: str | None = None
        self._bench_cache: dict[tuple[str, str, str], pd.Series | None] = {}

    def _clamp(self, d: str) -> str:
        return min(d, self._as_of_date) if self._as_of_date is not None else d

    def set_as_of(self, date_str: str | None) -> None:
        """设置查询日期上限锚点；None 表示不钳制。"""
        self._as_of_date = date_str

    def get_as_of(self) -> str | None:
        """返回当前查询钳制锚点。"""
        return self._as_of_date

    def attach_bars(self, bars_df: pd.DataFrame) -> None:
        """注入已排序的全量预载 bars，后续历史查询走本地切片。"""
        self._bars_df = bars_df

    def get_engine_bars(self, symbols: list[str] | None, trade_date: str,
                        lookback_start: str | None = None,
                        columns: list[str] | None = None) -> pd.DataFrame:
        """引擎用日线查询（含当日，受 as_of 钳制）。"""
        return self.backend.query_bars(
            symbols, lookback_start or "00000101", self._clamp(trade_date), columns=columns)

    def get_historical_bars(self, symbols: list[str] | None, end_date: str,
                            lookback_days: int = 365) -> pd.DataFrame:
        """返回 [end_date - lookback_days, 前一交易日] 历史 bars（不含 end_date）。"""
        if (window := self._clamped_window(end_date, lookback_days)) is None:
            return pd.DataFrame()
        start, prev = window
        if self._bars_df is None:
            return self.backend.query_bars(symbols, start, prev)
        sliced = self._bars_df.loc[start:prev]
        return (sliced if symbols is None
                else sliced[sliced.index.get_level_values("symbol").isin(symbols)])

    def get_calendar(self, start: str, end: str) -> list[str]:
        """透传交易日历（受 as_of 钳制）。"""
        return self.backend.get_calendar(start, self._clamp(end))

    def get_dividends_on_date(self, date_str: str) -> dict:
        """透传除权除息记录；超出 as_of 的未来日期返回空 dict。"""
        if self._as_of_date is not None and date_str > self._as_of_date:
            return {}
        return self.backend.get_dividends_on_date(date_str)

    def get_benchmark_returns(self, end_date: str, lookback_days: int = 252) -> pd.Series | None:
        """返回基准指数日收益序列（YYYYMMDD 索引），截止前一交易日。"""
        bench_fn = getattr(self.backend, "get_benchmark_bars", None) if self.benchmark else None
        if not callable(bench_fn) or (w := self._clamped_window(end_date, lookback_days)) is None:
            return None
        key = (self.benchmark, *w)
        if key not in self._bench_cache:
            bench = bench_fn(*key)
            col = None if (bench is None or bench.empty) else benchmark_price_column(bench)
            if col is None:
                self._bench_cache[key] = None
            else:
                ret = bench[col].pct_change()
                ret.index = pd.Index(pd.to_datetime(ret.index).strftime("%Y%m%d"))
                self._bench_cache[key] = ret.dropna()
        return self._bench_cache[key]

    def get_benchmark_trend(self, end_date: str, window: int = 30) -> float | None:
        """返回基准指数近 window 日累计收益；无数据返回 None。"""
        rets = self.get_benchmark_returns(end_date, lookback_days=window + 5)
        return None if (rets is None or rets.empty) else float((1 + rets.iloc[-window:]).prod() - 1)

    def _clamped_window(self, end_date: str, lookback_days: int) -> tuple[str, str] | None:
        end_date = self._clamp(end_date)
        prev = self.prev_trading_day(end_date)
        return None if prev is None else (_shift_days(end_date, lookback_days), prev)

    def prev_trading_day(self, date_str: str) -> str | None:
        """返回 date_str 之前最近的交易日（30 天窗口并缓存）。"""
        if date_str not in self._prev_day_cache:
            before = [d for d in self.get_calendar(_shift_days(date_str, 30), date_str)
                      if d < date_str]
            self._prev_day_cache[date_str] = before[-1] if before else None
        return self._prev_day_cache[date_str]
