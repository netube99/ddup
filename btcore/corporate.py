"""公司行为处理（除权除息）；红利税按除息日持股时长保守预扣。"""

import logging
from datetime import date

from btcore import types
from btcore.types import bar_get

logger = logging.getLogger(__name__)


def derived_trades(corporate_log: list) -> list[types.Trade]:
    """公司行为日志转换为衍生 trade_log 行（DIV / STK_DIV）。"""
    return [
        types.Trade(
            date=e["date"], symbol=e["symbol"],
            side="DIV" if e["type"] == "cash_div" else "STK_DIV", trigger="CORPORATE",
            price=0.0, shares=0 if e["type"] == "cash_div" else e["new_shares"],
            turnover=0.0, commission=0.0, stamp_tax=0.0, transfer_fee=0.0,
            slippage_amount=0.0, net_amount=e["net"] if e["type"] == "cash_div" else 0.0,
            reason=e["type"],
        )
        for e in corporate_log if e["type"] in ("cash_div", "stk_div")
    ]


def apply_condition_rescale(strategy, corporate_log: list) -> None:
    """除权除息后同步 rescale 策略 ConditionBuilder 的 trailing 锚点。"""
    if (rescale := getattr(getattr(strategy, "_cond", None), "rescale", None)) is None:
        return
    for entry in corporate_log:
        if (scale := entry.get("scale")) is not None:
            rescale(entry["symbol"], scale)


def adjust(account, today: str, day_bars, provider, log: list) -> None:
    """处理当日全部持仓的送转股与现金分红（现金分红按送转前股数计息）。"""
    if not (dividends := provider.get_dividends_on_date(today)):
        return
    for h in list(account.holdings.values()):
        if not (div := dividends.get(h.symbol)):
            continue
        stk, cash, pre_shares = div.get("stk_div", 0), div.get("cash_div", 0), h.shares
        if stk > 0:
            scale = 1.0 / (1.0 + stk)
            h.shares = max(1, int(pre_shares * (1 + stk)))
            _rescale_holding(h, scale)
            log.append({"date": today, "symbol": h.symbol, "type": "stk_div", "stk_div": stk,
                        "old_shares": pre_shares, "new_shares": h.shares, "scale": scale})
        if cash > 0:
            gross = cash * pre_shares
            days = (date.fromisoformat(today) - date.fromisoformat(h.entry_date)).days
            tax = 0.20 if days <= 30 else 0.10 if days <= 365 else 0.0
            net = gross * (1 - tax)
            account.cash += net
            h.cost = max(0.0, h.cost - net)
            bar = day_bars.get(h.symbol)
            pre_close = bar_get(bar, "pre_close", 0.0)
            if pre_close > 0:
                basis = pre_close * (1.0 + stk)
                scale = basis / (basis + cash)
                _rescale_holding(h, scale)
            else:
                scale = None
                logger.warning(
                    "cash_div %s %s 缺 bar 或 pre_close<=0（bar=%r），scale=None：不 rescale",
                    today, h.symbol, None if bar is None else "pre_close<=0",
                )
            log.append({"date": today, "symbol": h.symbol, "type": "cash_div",
                        "gross": gross, "tax_rate": tax, "net": net, "scale": scale})


def _rescale_holding(holding, scale: float) -> None:
    holding.entry_price *= scale
    holding.last_price *= scale
    for cond in holding.conditions:
        for key in ("price", "trigger_price", "drop_points"):
            if cond.get(key) is not None:
                cond[key] *= scale
