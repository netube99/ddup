"""INV2: Lot size - all holding shares must be multiples of 100."""

from tests.test_invariants.conftest import AccumulateBuyStrategy, run_steps


def test_inv2_lot_size(make_engine):
    engine, calendar = make_engine(
        AccumulateBuyStrategy(), "20240607", initial_capital=2_000_000, max_positions=5)
    run_steps(engine, calendar)
    for sym, h in engine.account.holdings.items():
        assert h.shares % 100 == 0, f"INV2 FAILED: {sym} shares={h.shares} not a multiple of 100"
