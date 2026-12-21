import logging

from btcore.match.core import (
    LIMIT_UNKNOWN,
    _warn_skip_reason,
    buy_checked,
    cap_by_volume,
    check_tradable,
    execute_sell,
    finalize_sell,
    is_valid_price,
    make_holding,
)
from btcore.types import bar_get

logger = logging.getLogger(__name__)
_DISPATCH: dict = {}
_BUY_DISPATCH: dict = {}
_REQUIRED_KEYS: dict[str, frozenset[str]] = {}


def register_condition_handler(condition_type: str, handler, required_keys=None):
    _DISPATCH[condition_type] = handler
    if required_keys:
        _REQUIRED_KEYS[condition_type] = frozenset(required_keys)


def register_buy_condition_handler(condition_type: str, handler):
    _BUY_DISPATCH[condition_type] = handler


def registered_condition_types() -> set[str]:
    return set(_DISPATCH) | set(_BUY_DISPATCH)


def validate_condition_types(conditions: list[dict]) -> None:
    for cond in conditions:
        ctype = cond.get("type", "")
        if ctype not in _DISPATCH:
            raise ValueError(f"未注册的条件单类型: {ctype!r}, 已注册: {list(_DISPATCH)}")
        req = _REQUIRED_KEYS.get(ctype, frozenset())
        if missing := req - set(cond):
            raise ValueError(f"条件单 {ctype} 缺必填键: {sorted(missing)} ({cond!r})")
        if "price" in req and not is_valid_price(cond.get("price")):
            raise ValueError(f"条件单 {ctype}.price 必须是正数: {cond.get('price')!r}")


def validate_buy_condition_types(orders: list[dict]) -> None:
    for order in orders:
        if (ctype := order.get("type", "")) not in _BUY_DISPATCH:
            raise ValueError(f"未注册的条件买入类型: {ctype!r}, 已注册: {list(_BUY_DISPATCH)}")


def _eval_trigger(bar, level: float, field: str, is_le: bool, *,
                  strict_open: bool = False, default_open=0.0) -> tuple:
    op, meta = bar_get(bar, "open", default_open), {"trigger_price": level}
    if strict_open and not is_valid_price(op):
        return False, 0.0, meta
    ext = bar_get(bar, field, op if default_open is not None else None)
    ok = is_valid_price if default_open is None else (lambda v: v is not None)
    hit = (lambda v: ok(v) and v <= level) if is_le else (lambda v: ok(v) and v >= level)
    if hit(op):
        return True, op, meta
    return (True, level, meta) if hit(ext) else (False, 0.0, meta)


def handle_stop_loss(holding, cond: dict, bar) -> tuple:
    return _eval_trigger(bar, cond["price"], "low", True, default_open=None)


def handle_take_profit(holding, cond: dict, bar) -> tuple:
    return _eval_trigger(bar, cond["price"], "high", False)


def handle_limit_buy(order: dict, bar) -> tuple:
    return _eval_trigger(bar, order["price"], "low", True, strict_open=True)


def handle_breakout_buy(order: dict, bar) -> tuple:
    return _eval_trigger(bar, order["price"], "high", False, strict_open=True)


def exit_conditions(account, bars: dict, limits_fn, costs_fn, slip_fn,
                    quiet: bool = False, slip_ticks: int | None = None) -> list:
    """执行未锁定持仓的条件卖出单。"""
    warn, trades = logger.debug if quiet else logger.warning, []
    for symbol, holding in list(account.holdings.items()):
        if holding.locked:
            continue
        if (bar := bars.get(symbol)) is None:
            warn("%s 无当日行情（停牌/缺数据）, 跳过条件单", symbol)
            continue
        td = bar_get(bar, "trade_date", "")
        for cond in holding.conditions or ():
            ctype = cond.get("type", "")
            if (handler := _DISPATCH.get(ctype)) is None:
                raise ValueError(f"未注册的条件单类型: {cond.get('type')} (symbol={symbol})")
            executed, fill_px, log_params = handler(holding, cond, bar)
            if not executed:
                continue
            _, down = limits_fn(symbol, bar, td)
            ticks = account.slippage_ticks if slip_ticks is None else slip_ticks
            if down is None:
                _warn_skip_reason(LIMIT_UNKNOWN, "SELL", warn, td, symbol)
            elif not is_valid_price(fill_px):
                warn("[%s] %s 条件单 %s 成交价非法 (%s), 顺延", td, symbol, ctype, fill_px)
            elif not is_valid_price(slipped := slip_fn(fill_px, ticks, -1)):
                warn("[%s] %s 条件单 %s 滑点后成交价非法 (%s), 跳过", td, symbol, ctype, slipped)
            elif fill_px <= down or slipped <= down:
                warn("[%s] %s 跌停无法卖出, 条件单 %s 顺延 (fill=%s limit_down=%s)",
                     td, symbol, ctype, slipped, down)
            elif (shares := cap_by_volume(bar, holding.shares, account)) < 100:
                warn("[%s] %s 成交量约束下可卖不足 100 股, 条件单 %s 顺延", td, symbol, ctype)
            else:
                t = execute_sell(account, holding, bar, fill_px, ctype, costs_fn, slip_fn,
                                 shares=shares, slip_ticks=slip_ticks)
                trades.append(t)
                logger.info("[%s] %s 条件单 %s 成交: fill=%s shares=%d %s",
                            td, symbol, ctype, t.price, t.shares, log_params)
                finalize_sell(account, holding, shares, desired=holding.shares,
                              warn=warn, trade_date=td)
            break
    return trades


def entry_conditions(account, bars: dict, orders: list[dict], max_positions: int,
                     limits_fn, costs_fn, slip_fn, quiet: bool = False,
                     slip_ticks: int | None = None) -> list:
    """执行条件买入单（T+1 盘中触发，单日有效）。"""
    warn, trades = logger.debug if quiet else logger.warning, []
    for order in orders or ():
        symbol = order["symbol"]
        if symbol in account.holdings:
            continue
        if len(account.holdings) >= max_positions:
            logger.info("持仓数已达 max_positions=%d, 继续条件买入 %s", max_positions, symbol)
        if (bar := bars.get(symbol)) is None:
            warn("%s 无当日行情（停牌/缺数据）, 跳过条件买入", symbol)
            continue
        td = bar_get(bar, "trade_date", "")
        executed, fill_px, log_params = _BUY_DISPATCH[order["type"]](order, bar)
        if not executed:
            continue
        up, down = limits_fn(symbol, bar, td)
        ticks = account.slippage_ticks if slip_ticks is None else slip_ticks
        if (reason := check_tradable(
            "BUY", fill_px, up, down, slip_fn=slip_fn, slip_ticks=ticks
        )) is not None:
            _warn_skip_reason(reason, "BUY", warn, td, symbol)
            continue
        raw_sh = order["shares"] if order.get("shares") is not None else order["value"] / fill_px
        req = int(raw_sh / 100) * 100
        if (shares := cap_by_volume(bar, req, account)) < 100:
            warn("[%s] %s 条件买入可买不足 100 股, 跳过", td, symbol)
            continue
        if shares < req:
            warn("[%s] %s 成交量约束截断买入: %d/%d", td, symbol, shares, req)
        if (t := buy_checked(account, symbol, bar, shares, fill_px, order["type"], td, warn,
                             costs_fn, slip_fn, slip_ticks=slip_ticks)) is not None:
            trades.append(t)
            logger.info("[%s] %s 条件买入 %s 成交: fill=%s shares=%d %s",
                        td, symbol, order["type"], t.price, t.shares, log_params)
            account.holdings[symbol] = make_holding(symbol, bar, shares, t.price)
    return trades


register_condition_handler("STOP_LOSS", handle_stop_loss, required_keys={"price"})
register_condition_handler("TAKE_PROFIT", handle_take_profit, required_keys={"price"})
register_condition_handler("TRAILING_TP", handle_stop_loss, required_keys={"price"})
register_buy_condition_handler("LIMIT_BUY", handle_limit_buy)
register_buy_condition_handler("BREAKOUT_BUY", handle_breakout_buy)
