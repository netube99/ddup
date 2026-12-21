from abc import ABC, abstractmethod
from typing import ClassVar

from btcore.filters import StockFilter
from btcore.strategy_tools import ConditionBuilder


class Strategy(ABC):
    """策略抽象基类；默认接线 FILTER_RULES -> StockFilter 与 conditions -> ConditionBuilder。"""

    REQUIRED_FIELDS: ClassVar[list[str]] = ["open", "high", "low", "close", "vol", "adj_factor"]
    FACTOR_SPECS: ClassVar[list[dict]] = []
    FACTOR_NODES: ClassVar[dict | None] = None
    MODEL_SPECS: ClassVar[list] = []
    FILTER_RULES: ClassVar[dict] = {}
    CONDITION_FACTORS: ClassVar[set[str]] = set()

    def __init__(
        self,
        config: dict,
        factor_specs: list[dict] | None = None,
        filter_rules: dict | None = None,
    ):
        self.config = config
        self.FACTOR_SPECS = list(
            factor_specs if factor_specs is not None else self.FACTOR_SPECS
        )
        self.FILTER_RULES = dict(
            filter_rules if filter_rules is not None else self.FILTER_RULES
        )
        self._cond = ConditionBuilder(self.config.get("conditions") or {})
        self._filter: StockFilter | None = None

    def get_universe(self, provider, start: str, end: str) -> list[str] | None:
        """返回交易股票池；None 表示全市场。"""
        return None

    def get_factor_universe(self, provider, start: str, end: str) -> list[str] | None:
        """返回因子计算股票池；None 表示沿用 get_universe()。"""
        return None

    def on_start(self, provider, first_date: str, end_date: str | None = None) -> None:
        """按 FILTER_RULES 初始化 StockFilter。"""
        self._filter = (
            StockFilter(provider.backend, first_date, self.FILTER_RULES, end_date=end_date)
            if self.FILTER_RULES else None
        )

    def on_fills(self, trades: list, provider) -> None:
        """每日 select 前通知当日成交列表（可选覆盖）。"""

    def on_tick(self, bars, snapshot, provider) -> dict | None:
        """每日 select 前维护状态，默认修剪已平仓标的 trailing 锚点。"""
        if snapshot is not None:
            self._cond.prune(set(snapshot.holdings.keys()))
        return None

    @abstractmethod
    def select(self, bars, account_snapshot, provider) -> dict: ...

    def calc_conditions(self, symbol, entry_price, bar, holding_days) -> list[dict]:
        """默认委托 ConditionBuilder 生成条件单。"""
        return self._cond.calc(symbol, entry_price, bar, holding_days)

    def filter_bars(self, bars: dict, date_str: str) -> dict:
        """执行 FILTER_RULES 过滤；已配置但未构建 _filter 时 fail-fast。"""
        if self._filter is not None:
            return self._filter.filter(bars, date_str)
        if self.FILTER_RULES:
            raise RuntimeError(
                "FILTER_RULES 已配置但 self._filter 未构建——"
                "on_start 必须调用 super().on_start(provider, first_date, end_date)"
            )
        return bars
