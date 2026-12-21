"""数据后端契约：抽象三方法（query_bars / get_calendar / get_dividends_on_date）。

鸭子类型可选能力（引擎经 getattr 探测，未实现即关闭）：get_benchmark_bars /
get_st_map / get_stock_industries / get_recent_listings / get_index_members /
backend_bar_columns。
"""

from __future__ import annotations

from abc import ABC, abstractmethod

import pandas as pd


class DataBackend(ABC):
    """数据后端抽象基类。"""

    @abstractmethod
    def query_bars(
        self, symbols: list[str] | None, start: str, end: str,
        columns: list[str] | None = None,
    ) -> pd.DataFrame:
        """查询 [start, end] 日线面板（MultiIndex(trade_date, symbol)）；symbols=[] 返回空。"""

    @abstractmethod
    def get_calendar(self, start: str, end: str) -> list[str]:
        """返回 [start, end] 区间升序交易日列表（YYYYMMDD）。"""

    @abstractmethod
    def get_dividends_on_date(self, date_str: str) -> dict[str, dict[str, float]]:
        """返回除权日分红记录 {symbol: {"stk_div": float, "cash_div": float}}。"""
