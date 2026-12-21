import math

from btcore.constants import COMMISSION_RATE, MIN_COMMISSION, STAMP_TAX_RATE, TRANSFER_FEE_RATE

_DEFAULTS = (
    ("commission_rate", COMMISSION_RATE), ("min_commission", MIN_COMMISSION),
    ("stamp_tax_rate", STAMP_TAX_RATE), ("transfer_fee_rate", TRANSFER_FEE_RATE),
)


def make_costs_fn(config: dict):
    """按 config 构造交易成本函数，缺省使用 constants 默认费率。"""
    vals = []
    for key, default in _DEFAULTS:
        val = float(config.get(key, default))
        if not math.isfinite(val) or val < 0:
            raise ValueError(f"{key} 必须是非负有限数值: {val!r}")
        vals.append(val)
    comm, min_comm, stamp, xfer = vals

    def calc(side: str, turnover: float) -> dict:
        return {
            "commission": max(turnover * comm, min_comm),
            "stamp_tax": turnover * stamp if side == "SELL" else 0.0,
            "transfer_fee": turnover * xfer,
        }

    return calc


calc_trade_costs = make_costs_fn({})
