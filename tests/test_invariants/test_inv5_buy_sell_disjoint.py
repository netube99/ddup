"""INV5: Same-day buy/sell disjoint - must not buy and sell same symbol."""

import pytest

from tests.test_invariants.conftest import AccumulateBuyStrategy


def test_inv5_buy_sell_disjoint_rejects(make_engine):
    def _conflict(bars, snap):
        syms = list(bars)
        return {"buy": syms[:2], "sell": [syms[1]]} if len(syms) >= 2 else {"buy": [], "sell": []}

    engine, calendar = make_engine(
        AccumulateBuyStrategy(select_fn=_conflict), "20240610", max_positions=5)
    with pytest.raises(ValueError, match="冲突"):
        engine.compute_pending(calendar[0])
