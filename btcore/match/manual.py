import logging

from btcore.match.core import (
    buy_checked,
    cap_by_volume,
    execute_sell,
    finalize_sell,
    make_holding,
    position_value,
    resolve_exec_bar,
)

logger = logging.getLogger(__name__)


def _sell_leg(account, holding, bar, symbol, trigger, limits_fn, costs_fn, slip_fn, warn, *,
              desired: int | None = None, amount: float | None = None, full_exit: bool = False):
    if (res := resolve_exec_bar("SELL", symbol, bar, account, limits_fn, slip_fn, warn)) is None:
        return None
    px, td = res
    if full_exit:
        want = shares = holding.shares
    else:
        want = (
            min(int(amount / px / 100) * 100, holding.shares) if amount is not None
            else desired if desired is not None else holding.shares
        )
        shares = cap_by_volume(bar, min(want, holding.shares), account)
        if shares < 100:
            warn("[%s] %s 可卖股数不足 100 (受成交量约束), 跳过", td, symbol)
            return None
    trade = execute_sell(account, holding, bar, px, trigger, costs_fn, slip_fn, shares=shares)
    finalize_sell(account, holding, shares, desired=want, warn=warn, trade_date=td)
    return trade


def _buy_leg(account, symbol, bar, amount, trigger, limits_fn, costs_fn, slip_fn, warn, skip_msg):
    if (res := resolve_exec_bar("BUY", symbol, bar, account, limits_fn, slip_fn, warn)) is None:
        return None
    px, td = res
    shares = cap_by_volume(bar, int(amount / px / 100) * 100, account)
    if shares < 100:
        warn(skip_msg, td, symbol, px)
        return None
    return buy_checked(account, symbol, bar, shares, px, trigger, td, warn, costs_fn, slip_fn)


def manual_sell(account, bars: dict, sell_symbols: list, limits_fn, costs_fn, slip_fn,
                shares_map: dict | None = None, quiet: bool = False,
                trigger: str = "MANUAL", reasons_map: dict | None = None) -> list:
    """手动卖出；shares_map 为 None 时清仓，否则按指定股数部分卖出。"""
    warn, trades = logger.debug if quiet else logger.warning, []
    for symbol in sell_symbols:
        if (holding := account.holdings.get(symbol)) is None:
            warn("卖出名单含未持仓标的 %s, 跳过", symbol)
            continue
        desired = holding.shares if shares_map is None else shares_map.get(symbol, holding.shares)
        trig = (reasons_map or {}).get(symbol, trigger)
        if (t := _sell_leg(account, holding, bars.get(symbol), symbol, trig,
                           limits_fn, costs_fn, slip_fn, warn, desired=desired)) is not None:
            trades.append(t)
    return trades


def manual_buy(account, bars: dict, buy_symbols: list, max_positions: int, limits_fn,
               costs_fn, slip_fn, weights_map: dict | None = None, quiet: bool = False) -> list:
    """手动买入（仅新标的）；weights_map 为 None 时等权分配。"""
    if max_positions <= 0:
        return []
    warn, trades = logger.debug if quiet else logger.warning, []
    open_val = account.cash + sum(
        position_value(h, bars.get(s), account) for s, h in account.holdings.items()
    )
    base_amt = open_val / max_positions
    eligible = [s for s in buy_symbols if s not in account.holdings]
    for idx, symbol in enumerate(eligible):
        if symbol in account.holdings:
            continue
        if len(account.holdings) >= max_positions:
            logger.info("持仓数已达 max_positions=%d, 继续买入 %s", max_positions, symbol)
        amt = (min(open_val * weights_map[symbol], account.cash) if weights_map is not None
               else min(base_amt, account.cash / (len(eligible) - idx)))
        bar = bars.get(symbol)
        if (t := _buy_leg(account, symbol, bar, amt, "MANUAL", limits_fn, costs_fn, slip_fn,
                          warn, "[%s] %s 买入金额不足 100 股, fill=%s 跳过")) is not None:
            trades.append(t)
            account.holdings[symbol] = make_holding(symbol, bar, t.shares, t.price)
    return trades


def rebalance_to_targets(account, bars: dict, targets: dict, max_positions: int,
                         limits_fn, costs_fn, slip_fn, quiet: bool = False) -> list:
    """按目标市值调仓（trigger='TARGET'），先卖后买；target<=0 显式清仓。"""
    warn, trades, sells, buys = logger.debug if quiet else logger.warning, [], [], []
    for symbol, target in targets.items():
        holding, bar = account.holdings.get(symbol), bars.get(symbol)
        if holding is not None and bar is None:
            warn("%s 无当日行情（停牌/缺数据）, 跳过调仓", symbol)
            continue
        diff = target - (position_value(holding, bar, account) if holding is not None else 0.0)
        if diff < 0 and holding is not None:
            sells.append((symbol, -diff, target <= 0))
        elif diff > 0:
            buys.append((symbol, diff))
    for symbol, amount, full_exit in sells:
        if (t := _sell_leg(account, account.holdings[symbol], bars[symbol], symbol, "TARGET",
                           limits_fn, costs_fn, slip_fn, warn,
                           amount=amount, full_exit=full_exit)) is not None:
            trades.append(t)
    for symbol, amount in buys:
        holding, bar = account.holdings.get(symbol), bars.get(symbol)
        if holding is None and len(account.holdings) >= max_positions:
            logger.info("%s 持仓已达 max_positions=%d, 继续新买", symbol, max_positions)
        t = _buy_leg(account, symbol, bar, amount, "TARGET", limits_fn, costs_fn, slip_fn,
                     warn, "[%s] %s 目标加仓金额不足 100 股, 跳过 (fill=%s)")
        if t is None:
            continue
        trades.append(t)
        if holding is None:
            account.holdings[symbol] = make_holding(symbol, bar, t.shares, t.price)
        else:
            holding.shares += t.shares
            holding.cost += t.price * t.shares
            holding.entry_price = holding.cost / holding.shares
            holding.last_price, holding.locked = t.price, True
    return trades
