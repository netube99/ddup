"""INV4: T+1 lock - new buys locked during same-day condition check, unlocked after step."""

from btcore import limits
from btcore.costs import calc_trade_costs
from btcore.match.conditions import exit_conditions
from btcore.slippage import apply_slippage
from tests.conftest import make_account, make_bar, make_holding
from tests.test_invariants.conftest import AccumulateBuyStrategy, run_steps


def test_inv4_t1_lock_unlocks_after_step(make_engine):
    engine, calendar = make_engine(
        AccumulateBuyStrategy({"slippage_ticks": 0, "max_positions": 1, "top_k": 30}),
        "20240610", max_positions=1,
    )
    run_steps(engine, calendar[:1])
    holdings = list(engine.account.holdings.values())
    assert holdings and all(not h.locked for h in holdings)


def test_inv4_t1_lock_skips_condition_on_same_day():
    acc = make_account(cash=1_000_000.0, slippage_ticks=0, holdings={
        "TEST.SH": make_holding(symbol="TEST.SH", shares=500, entry_date="20240603",
                                locked=True, conditions=[{"type": "STOP_LOSS", "price": 9.0}])})
    bars = {"TEST.SH": make_bar(open=8.0, high=9.0, low=7.5, close=8.0,
                                pre_close=10.0, up_limit=11.0, down_limit=9.0, symbol="TEST.SH")}
    trades = exit_conditions(acc, bars, limits.get_limit_prices, calc_trade_costs, apply_slippage)
    assert trades == [] and "TEST.SH" in acc.holdings
