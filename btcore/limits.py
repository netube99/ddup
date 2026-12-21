import math
from decimal import ROUND_HALF_UP, Decimal

from btcore.constants import PLATE_LIMIT_RULES
from btcore.types import bar_get


def _missing(v) -> bool:
    return v is None or (isinstance(v, float) and math.isnan(v))


def _round2_half_up(pre_close: float, factor: float) -> float:
    exact = Decimal(repr(pre_close)) * Decimal(repr(factor))
    return float(exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _get_plate_rate(symbol: str, today: str) -> float | None:
    if symbol.endswith(".BJ"):
        return PLATE_LIMIT_RULES["BJ"]["rate"]
    if symbol.startswith(("688", "689")):
        return PLATE_LIMIT_RULES["688"]["rate"]
    prefix = symbol[:3]
    if prefix.startswith("30"):
        rule = PLATE_LIMIT_RULES.get(prefix, PLATE_LIMIT_RULES["300"])
        return rule["new_rate"] if today >= rule["switch_date"] else rule["rate"]
    return PLATE_LIMIT_RULES["default"]["rate"]


def get_limit_prices(symbol: str, bar, today: str) -> tuple:
    """获取当日涨跌停价，缺失时按 pre_close 与板块规则 HALF_UP 推导。"""
    up, down = bar_get(bar, "up_limit"), bar_get(bar, "down_limit")
    if not _missing(up) and not _missing(down):
        return up, down
    pre_close = bar_get(bar, "pre_close", 0.0)
    rate = None if _missing(pre_close) or pre_close <= 0 else _get_plate_rate(symbol, today)
    if rate is None:
        return None, None
    return _round2_half_up(pre_close, 1 + rate), _round2_half_up(pre_close, 1 - rate)
