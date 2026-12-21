"""INV1: Accounting identity - cash + holdings_market_value == total_value."""

import math

from tests.test_invariants.conftest import AccumulateBuyStrategy, run_steps


def test_inv1_account_identity(make_engine):
    strategy = AccumulateBuyStrategy(
        select_fn=lambda bars, snap: {"buy": [next(iter(bars))], "sell": []})
    engine, calendar = make_engine(strategy, "20240607", max_positions=10)
    run_steps(engine, calendar[:2])
    acct = engine.account
    computed = acct.cash + sum(h.shares * h.last_price for h in acct.holdings.values())
    assert math.isclose(computed, acct.total_value, rel_tol=1e-6), (
        f"INV1 FAILED: total_value={acct.total_value}, cash+holdings={computed}"
    )
