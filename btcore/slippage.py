"""A 股最小变动价位 0.01 元滑点计算。"""

from decimal import ROUND_HALF_UP, Decimal

from btcore.constants import TICK_SIZE


def apply_slippage(price: float, ticks: int, direction: int) -> float:
    """price ± ticks * 0.01，Decimal(repr) HALF_UP 舍入到分。"""
    moved = Decimal(repr(price)) + direction * ticks * Decimal(str(TICK_SIZE))
    return float(moved.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
