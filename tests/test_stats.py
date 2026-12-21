"""Statistics, round-trip, friction, complexity, and benchmark comparison tests."""
import math
from types import SimpleNamespace

import pandas as pd
import pytest

from btcore.stats import calculate_statistics

_TRADE_COLS = [
    "date", "symbol", "side", "trigger", "price", "shares", "turnover",
    "commission", "stamp_tax", "transfer_fee", "slippage_amount", "net_amount", "reason",
]
SAMPLE_TRADES = [
    ["20240603", "AAA", "BUY", "MANUAL", 10.0, 1000, 10000.0, 5.0, 0.0, 0.1, 2.0, -10007.1, ""],
    ["20240603", "BBB", "BUY", "MANUAL", 20.0, 1000, 20000.0, 10.0, 0.0, 0.2, 4.0, -20014.2, ""],
    ["20240605", "AAA", "SELL", "MANUAL", 12.0, 1000, 12000.0, 6.0, 12.0, 0.1, 3.0, 11978.9, ""],
]
_VALS = [1_000_000.0, 1_010_000.0, 1_005_000.0, 1_020_000.0, 1_030_000.0]


def _t(d, sym, side, trig, px, sh, comm=0.0, tax=0.0, tf=0.0, slip=0.0, net=0.0, why=""):
    return [d, sym, side, trig, px, sh, px * sh, comm, tax, tf, slip, net, why]


_BUY100 = _t("20240603", "AAA", "BUY", "MANUAL", 10.0, 100, 5.0, 0.0, 0.1, 2.0, -1007.1)
_BUY1K = _t("20240603", "AAA", "BUY", "MANUAL", 10.0, 1000, 5.0, 0.0, 0.1, 2.0, -10007.1)


def make_account_daily(values, n_holdings=None, initial=1_000_000.0):
    data = {"date": [f"202406{3 + i:02d}" for i in range(len(values))],
            "total_value": values, "initial_capital": [initial] * len(values)}
    if n_holdings is not None:
        data["n_holdings"] = n_holdings
    return pd.DataFrame(data)


def make_trades(rows): return pd.DataFrame(rows, columns=_TRADE_COLS)


def _calc(values, trades=(), n_holdings=None, bench=None, holdings=None):
    bdf = None if bench is None else pd.DataFrame(
        {"date": [f"202406{3 + i:02d}" for i in range(len(bench))], "close": bench})
    return calculate_statistics(make_account_daily(values, n_holdings), make_trades(trades),
                                bdf, holdings=holdings)


class TestFrictionAndComplexity:
    def test_trading_friction_values(self):
        s = _calc(_VALS, SAMPLE_TRADES, [0, 2, 2, 3, 3])
        fr, cost = s["trading_friction"], 42.4
        assert fr["total_cost"] == pytest.approx(cost)
        assert fr["cost_per_trade"] == pytest.approx(cost / 3)
        assert fr["cost_pct_of_turnover"] == pytest.approx(cost / 42000.0)
        assert fr["slippage_share"] == pytest.approx(9.0 / cost)
        assert fr["no_cost_total_return"] == pytest.approx((1_030e3 + cost) / 1e6 - 1.0)
        assert fr["annualized_cost_drag"] > 0 and fr["no_cost_total_return"] > s["total_return"]
        assert fr["cost_pct_of_gross_profit"] == pytest.approx(cost / 1971.8)

    def test_management_complexity_values(self):
        mc = _calc(_VALS, SAMPLE_TRADES, [0, 2, 2, 3, 3])["management_complexity"]
        assert (mc["max_positions"], mc["max_trades_per_day"]) == (3, 2)
        assert mc["avg_trades_per_day"] == pytest.approx(0.6)
        assert mc["active_day_ratio"] == pytest.approx(0.4)
        assert mc["avg_trades_per_active_day"] == pytest.approx(1.5)
        assert mc["avg_buy_amount"] == pytest.approx(15e3)
        assert mc["min_buy_amount"] == pytest.approx(10e3)
        apv = (1_010e3 / 2 + 1_005e3 / 2 + 1_020e3 / 3 + 1_030e3 / 3) / 4
        assert mc["avg_position_value"] == pytest.approx(apv)


class TestRoundTrip:
    def test_round_trip_through_stk_div(self):
        rt = _calc([1e6, 1_010e3, 1_010_020.0], [
            _BUY100, _t("20240604", "AAA", "STK_DIV", "CORPORATE", 0.0, 200, why="stk_div"),
            _t("20240605", "AAA", "SELL", "MANUAL", 5.1, 200, 5.0, 0.51, 0.1, 1.0, 1013.39),
        ], [1, 1, 0])["round_trip"]
        assert rt["summary"]["total_realized_pnl"] == pytest.approx(6.29, abs=0.01)
        assert rt["trip_detail"][0]["shares"] == 200
        assert rt["trip_detail"][0]["pnl"] == pytest.approx(6.29, abs=0.01)

    def test_round_trip_same_day_div_before_sell(self):
        rt = _calc([1e6, 1_005e3, 1_005_050.0], [
            _BUY100,
        _t("20240605", "AAA", "SELL", "MANUAL", 10.5, 100, 5.0, 0.525, 0.1, 1.0, 1043.375),
            _t("20240605", "AAA", "DIV", "CORPORATE", 0.0, 0, net=50.0, why="cash_div"),
        ], [1, 0, 0])["round_trip"]
        assert rt["summary"]["total_dividend_received"] == pytest.approx(50.0, abs=0.01)
        assert rt["summary"]["total_realized_pnl"] == pytest.approx(86.275, abs=0.01)


class TestAttributionAndBenchmark:
    def test_empty_trades_zero_dicts(self):
        s = _calc([1e6, 1_010e3], [], [0, 1])
        fr, mc = s["trading_friction"], s["management_complexity"]
        assert set(fr) == {
            "total_cost", "cost_per_trade", "cost_pct_of_turnover", "annualized_cost_drag",
            "cost_pct_of_gross_profit", "no_cost_total_return", "slippage_share"}
        assert all(v == 0.0 for v in fr.values())
        assert (mc["max_positions"], mc["max_trades_per_day"],
                mc["avg_trades_per_day"]) == (1, 0, 0.0)

    def test_missing_n_holdings_degrades(self):
        mc = _calc([1e6, 1_010e3], SAMPLE_TRADES)["management_complexity"]
        assert (mc["max_positions"], mc["avg_position_value"],
                mc["max_trades_per_day"]) == (0, 0.0, 2)

    def test_sell_source_attribution(self):
        trades = SAMPLE_TRADES + [
            _t("20240604", "CCC", "BUY", "MANUAL", 10.0, 1000, 5.0, 0.0, 0.1, 2.0, -10007.1),
            _t("20240606", "CCC", "SELL", "TRAILING_TP", 9.0, 1000, 5.0, 9.0, 0.1, 2.0,
               8983.9, "tp"),
            _t("20240607", "BBB", "SELL", "STOP_LOSS", 22.0, 1000, 6.0, 22.0, 0.2, 4.0,
               21968.0, "sl")]
        src = _calc(_VALS, trades, [0, 2, 2, 3, 3])["sell_source"]
        assert set(src) == {"MANUAL", "TRAILING_TP", "STOP_LOSS"}
        assert src["MANUAL"]["count"] == 1 and src["MANUAL"]["total_pnl"] == pytest.approx(1971.8)
        assert src["MANUAL"]["win_rate"] == 1.0
        assert src["MANUAL"]["avg_holding_days"] == pytest.approx(2)
        assert src["TRAILING_TP"]["total_pnl"] == pytest.approx(-1023.2)
        assert src["TRAILING_TP"]["win_rate"] == 0.0
        assert src["STOP_LOSS"]["total_pnl"] == pytest.approx(1953.8)

    def test_sell_source_empty(self): assert _calc([1e6, 1_010e3], [], [0, 1])["sell_source"] == {}

    def test_round_trip_partial_sell_fee_allocation(self):
        trips = _calc([1e6, 1_005e3, 1_010e3], [
            _BUY1K, _t("20240605", "AAA", "SELL", "MANUAL", 12.0, 400, 5.0, 4.8, 0.1, 1.0, 4789.1),
            _t("20240608", "AAA", "SELL", "MANUAL", 13.0, 600, 5.0, 7.8, 0.1, 1.0, 7786.1),
        ], [1, 1, 0])["round_trip"]["trip_detail"]
        assert [t["shares"] for t in trips] == [400, 600]
        assert trips[0]["pnl"] == pytest.approx(4789.1 - 10007.1 * 0.4, abs=0.01)
        assert trips[1]["pnl"] == pytest.approx(7786.1 - 10007.1 * 0.6, abs=0.01)
        assert sum(t["pnl"] for t in trips) == pytest.approx(4789.1 + 7786.1 - 10007.1, abs=0.01)

    def test_round_trip_missing_net_amount_falls_back(self, caplog):
        rows = [[*r[:11], None, r[12]] for r in SAMPLE_TRADES if r[1] == "AAA"]
        rt = _calc([1e6, 1_010e3, 1_020e3], rows, [1, 1, 0])["round_trip"]
        assert rt["summary"]["total_realized_pnl"] == pytest.approx(2000.0, abs=0.01)
        assert "缺 net_amount" in caplog.text

    def test_open_position_cost_basis_includes_fees(self):
        op = _calc([1e6, 1_010e3], [_BUY1K], [1, 1],
                   holdings={"AAA": SimpleNamespace(last_price=11.0)})[
            "round_trip"]["open_positions"][0]
        assert op["cost_basis"] == pytest.approx(10007.1, abs=0.01)
        assert op["pnl"] == pytest.approx(11000.0 - 10007.1, abs=0.01)

    def test_first_day_return_and_drawdown_from_initial_capital(self):
        s = _calc([990e3, 985e3, 995e3], [], [1, 1, 1])
        assert s["total_return"] == pytest.approx(-0.005)
        assert s["max_drawdown"] == pytest.approx(0.015)
        assert (s["profit_days"], s["loss_days"], s["max_dd_unrecovered"]) == (1, 2, True)
        assert s["win_rate"] == pytest.approx(1 / 3)

    def test_benchmark_strategy_return_matches_total_return(self):
        s = _calc([1_003e3, 1_010e3, 1_020e3, 1_030e3], bench=[1000, 1010, 1005, 1020])
        assert s["benchmark_compare"]["strategy_total_return"] == pytest.approx(s["total_return"])
        assert s["total_return"] == pytest.approx(0.03)

    def test_short_window_tracking_error_zero_not_nan(self):
        te = _calc([1e6, 1_010e3], bench=[1000.0, 990.0])["benchmark_compare"]["tracking_error"]
        assert math.isfinite(te) and te == 0.0

    def test_corporate_action_rows_excluded_from_trade_counts(self):
        s = _calc([1e6, 1_001e3, 1_003e3], [
            _BUY1K, _t("20240604", "AAA", "STK_DIV", "CORPORATE", 0.0, 1500, why="10送5"),
            _t("20240604", "BBB", "ADJUST", "CORPORATE", 0.0, 300, why="live"),
            _t("20240605", "AAA", "SELL", "MANUAL", 12.0, 1500, 6.0, 18.0, 0.1, 3.0, 17972.9),
        ], [0, 1, 1])
        mc = s["management_complexity"]
        assert (s["trade_count"], mc["max_trades_per_day"]) == (2, 1)
        assert mc["avg_trades_per_day"] == pytest.approx(2 / 3)
        assert mc["avg_trades_per_active_day"] == pytest.approx(1.0)
        assert mc["active_day_ratio"] == pytest.approx(2 / 3)
        assert mc["min_buy_amount"] == pytest.approx(10000.0)
        assert s["trading_friction"]["cost_per_trade"] == pytest.approx(17.1)

    def test_benchmark_compare_missing_price_column_returns_empty(self):
        bench = pd.DataFrame(
            {"date": ["20240603", "20240604", "20240605"], "dummy": [1.0, 1.0, 1.0]}
        )
        assert calculate_statistics(make_account_daily([1e6, 1_010e3, 1_020e3]),
                                    make_trades([]), bench)["benchmark_compare"] == {}

    def test_benchmark_compare_close_only_backend_unchanged(self):
        assert math.isfinite(_calc([1e6, 1_010e3, 1_020e3], bench=[1000, 1010, 1020])[
            "benchmark_compare"]["beta"])

    def test_annualized_return_zero_final_value_is_full_loss(self):
        s = _calc([1e6, 0.0])
        assert (s["total_return"], s["annualized_return"]) == (-1.0, -1.0)

    def test_monthly_and_yearly_returns_exact(self):
        df = make_account_daily([1e6, 1.1e6, 1.21e6, 1.331e6])
        df["date"] = ["20240131", "20240229", "20250131", "20250228"]
        s = calculate_statistics(df, make_trades([]))
        assert s["monthly_returns"] == pytest.approx(
            {"2024-02": 0.1, "2025-01": 0.1, "2025-02": 0.1}
        )
        assert s["yearly_returns"] == pytest.approx({"2025": 1.331 / 1.1 - 1.0})
