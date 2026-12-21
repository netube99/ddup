"""INV7: Condition fill price must be within [low, high] of the day."""
import pytest

from btcore.match.conditions import handle_stop_loss
from tests.conftest import make_holding


@pytest.mark.parametrize("stop, bar, exp_exec, exp_px", [
    (8.5, {"open": 8.0, "high": 8.5, "low": 7.8, "close": 8.2}, True, 8.0),
    (8.58, {"open": 9.0, "high": 9.2, "low": 8.5, "close": 8.7}, True, 8.58),
    (8.0, {"open": 9.0, "high": 9.2, "low": 8.9, "close": 9.1}, False, None),
])
def test_inv7_stop_loss_fill_range(stop, bar, exp_exec, exp_px):
    h = make_holding(symbol="TEST.SH", shares=100, entry_date="20240101", last_price=bar["open"])
    executed, fill_px, _ = handle_stop_loss(h, {"type": "STOP_LOSS", "price": stop}, bar)
    assert executed is exp_exec and (not exp_exec or (bar["low"] <= fill_px <= bar["high"]
                                                      and fill_px == exp_px))
