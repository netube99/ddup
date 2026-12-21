from btcore.types import Holding, Trade, bar_get

LIMIT_UNKNOWN, INVALID_PRICE = "LIMIT_UNKNOWN", "INVALID_PRICE"
LIMIT_UP, LIMIT_DOWN = "LIMIT_UP", "LIMIT_DOWN"
_SKIP_MSGS = {
    LIMIT_UNKNOWN: "[%s] %s 涨跌停无法判定, 跳过%s",
    INVALID_PRICE: "[%s] %s 成交价非法, 跳过%s",
    LIMIT_UP: "[%s] %s 涨停不买, 跳过%s",
    LIMIT_DOWN: "[%s] %s 跌停不卖, 跳过%s",
}


def is_valid_price(p) -> bool:
    return p is not None and p == p and p > 0


def exec_price(bar, account):
    return bar_get(bar, getattr(account, "execution_price", "open"))


def _date(bar) -> str:
    return bar["trade_date"] if isinstance(bar, dict) else bar.trade_date


def make_holding(symbol: str, bar, shares: int, fill_price: float) -> Holding:
    return Holding(
        symbol=symbol, shares=shares, entry_date=_date(bar), entry_price=fill_price,
        cost=fill_price * shares, last_price=fill_price, locked=True,
    )


def cap_by_volume(bar, shares: int, account) -> int:
    ratio = getattr(account, "order_volume_ratio", None)
    vol = bar_get(bar, "vol") if ratio is not None else None
    return shares if (ratio is None or vol is None or vol != vol) else min(
        shares, int(vol * ratio) * 100
    )


def apply_partial_sell(holding, sold: int) -> None:
    rem = holding.shares - sold
    holding.cost *= rem / holding.shares
    holding.shares = rem


def finalize_sell(account, holding, shares: int, desired: int | None = None,
                  warn=None, trade_date: str = "") -> None:
    if shares >= holding.shares:
        del account.holdings[holding.symbol]
        return
    if warn is not None and desired is not None and shares < desired:
        warn("[%s] %s 成交量约束截断卖出: %d/%d", trade_date, holding.symbol, shares, desired)
    apply_partial_sell(holding, shares)


def check_tradable(side: str, price, up, down, *, slip_fn=None, slip_ticks: int = 0) -> str | None:
    """校验涨跌停可判定、价格合法且未封板（含可选滑点后价格）。"""
    if up is None or down is None or up != up or down != down:
        return LIMIT_UNKNOWN
    if not is_valid_price(price):
        return INVALID_PRICE
    if (side == "BUY" and price >= up) or (side == "SELL" and price <= down):
        return LIMIT_UP if side == "BUY" else LIMIT_DOWN
    if slip_fn is not None:
        slipped = slip_fn(price, slip_ticks, 1 if side == "BUY" else -1)
        return check_tradable(side, slipped, up, down)
    return None


def _warn_skip_reason(reason: str, side: str, warn, trade_date: str, symbol: str) -> None:
    verb = "买入" if side == "BUY" else "卖出"
    msg = _SKIP_MSGS.get(reason)
    if msg is not None:
        warn(msg, trade_date, symbol, verb)
    else:
        warn("[%s] %s 不可成交 (%s), 跳过%s", trade_date, symbol, reason, verb)


def resolve_exec_bar(side: str, symbol: str, bar, account, limits_fn, slip_fn, warn):
    """取执行价与交易日并校验涨跌停，不可成交时告警返回 None。"""
    if bar is None:
        warn("%s 无当日行情（停牌/缺数据）, 跳过%s", symbol, "买入" if side == "BUY" else "卖出")
        return None
    px, td = exec_price(bar, account), bar_get(bar, "trade_date", "")
    up, down = limits_fn(symbol, bar, td)
    reason = check_tradable(side, px, up, down, slip_fn=slip_fn, slip_ticks=account.slippage_ticks)
    if reason is not None:
        _warn_skip_reason(reason, side, warn, td, symbol)
        return None
    return px, td


def _execute_trade(account, side: str, symbol: str, bar, shares: int, fill_price: float,
                   trigger: str, costs_fn, slip_fn, slip_ticks: int | None = None) -> Trade:
    d = 1 if side == "BUY" else -1
    ticks = account.slippage_ticks if slip_ticks is None else slip_ticks
    slipped = slip_fn(fill_price, ticks, d)
    raw_to, slip_to = fill_price * shares, slipped * shares
    c = costs_fn(side, slip_to)
    fees = c["commission"] + c["transfer_fee"] + (0.0 if side == "BUY" else c["stamp_tax"])
    net = -(slip_to + fees) if side == "BUY" else slip_to - fees
    account.cash += net
    return Trade(
        date=_date(bar), symbol=symbol, side=side, trigger=trigger, price=slipped,
        shares=shares, turnover=raw_to, commission=c["commission"], stamp_tax=c["stamp_tax"],
        transfer_fee=c["transfer_fee"], slippage_amount=d * (slip_to - raw_to),
        net_amount=net, reason=trigger,
    )


def execute_sell(account, holding, bar, fill_price: float, trigger: str, costs_fn, slip_fn,
                 shares: int | None = None, slip_ticks: int | None = None) -> Trade:
    sh = holding.shares if shares is None else shares
    return _execute_trade(account, "SELL", holding.symbol, bar, sh,
                          fill_price, trigger, costs_fn, slip_fn, slip_ticks)


def execute_buy(account, symbol: str, bar, shares: int, fill_price: float, trigger: str,
                costs_fn, slip_fn, slip_ticks: int | None = None) -> Trade:
    return _execute_trade(account, "BUY", symbol, bar, shares, fill_price,
                          trigger, costs_fn, slip_fn, slip_ticks)


def buy_checked(account, symbol, bar, shares, base_price, trigger, trade_date,
                warn, costs_fn, slip_fn, slip_ticks: int | None = None) -> Trade | None:
    ticks = account.slippage_ticks if slip_ticks is None else slip_ticks
    est_to = slip_fn(base_price, ticks, 1) * shares
    c = costs_fn("BUY", est_to)
    need = est_to + c["commission"] + c["transfer_fee"]
    if account.cash < need:
        warn("[%s] %s 现金不足 (need=%.2f cash=%.2f) 跳过", trade_date, symbol, need, account.cash)
        return None
    return execute_buy(account, symbol, bar, shares, base_price, trigger,
                       costs_fn, slip_fn, slip_ticks)


def position_value(holding, bar, account) -> float:
    px = exec_price(bar, account) if bar is not None else None
    return holding.shares * (px if is_valid_price(px) else holding.last_price)
