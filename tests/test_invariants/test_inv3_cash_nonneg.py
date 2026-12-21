"""INV3: Cash non-negative - account.cash must never go below 0."""

from tests.test_invariants.conftest import AccumulateBuyStrategy, run_steps


def test_inv3_cash_nonneg(make_engine):
    engine, calendar = make_engine(AccumulateBuyStrategy(), "20240610", max_positions=5)
    def _check(today, eng):
        assert eng.account.cash >= -1e-6, f"INV3 FAILED at {today}: cash={eng.account.cash}"
    run_steps(engine, calendar, on_day=_check)
