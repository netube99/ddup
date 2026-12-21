"""Architecture evaluation probes using synthetic bars and temp DBs."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from btcore import database  # noqa: E402
from btcore.backend import DataBackend  # noqa: E402
from btcore.engine import Engine  # noqa: E402
from btcore.factors import library as factor_library  # noqa: E402
from btcore.provider import DataProvider  # noqa: E402
from btcore.strategy import Strategy  # noqa: E402
from btcore.strategy_loader import build_strategy  # noqa: E402
from research.live import LedgerStore, run_signal  # noqa: E402

SYMBOL, DAYS = "000001.SZ", ["20240603", "20240604", "20240605"]
_BAR_VALS = {"open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "vol": 1000.0,
             "adj_factor": 1.0, "pre_close": 10.0, "up_limit": 11.0, "down_limit": 9.0}

class SyntheticBackend(DataBackend):
    def __init__(self, days: list[str], missing: set[str] | None = None):
        self.days, self.missing = days, missing or set()
    def get_calendar(self, start: str, end: str) -> list[str]:
        return [d for d in self.days if start <= d <= end]
    def get_dividends_on_date(self, date_str: str) -> dict: return {}
    def query_bars(self, symbols, start: str, end: str, columns=None) -> pd.DataFrame:
        dates = [] if symbols is not None and SYMBOL not in symbols else [
            d for d in self.days if start <= d <= end and d not in self.missing]
        idx = pd.MultiIndex.from_tuples(
            [(d, SYMBOL) for d in dates], names=["trade_date", "symbol"])
        df = pd.DataFrame({k: [v] * len(idx) for k, v in _BAR_VALS.items()}, index=idx)
        return df if columns is None else df[columns]

class AgeExit(Strategy):
    def select(self, bars: dict, snapshot, provider) -> dict:
        return {"sell": [s for s, h in snapshot.holdings.items() if h.holding_days >= 3]}

def live_gap() -> dict:
    store = LedgerStore(":memory:")
    try:
        store.init_account(DAYS[0], 9000.0, 10000.0)
        store.append_fill(DAYS[0], SYMBOL, "OPENING", price=10.0, shares=100,
                          created_at="2026-10-19T00:00:00")
        eng, cal = run_signal(AgeExit(config={"benchmark": ""}),
                              DataProvider(SyntheticBackend(DAYS, {DAYS[1]})), store, DAYS[-1])
        days, sell = eng.account.holdings[SYMBOL].holding_days, eng.pending_actions["sell"]
        return {"calendar": cal, "actual_holding_days": days, "expected_holding_days": 3,
                "actual_sell": sell, "expected_sell": [SYMBOL],
                "contract_satisfied": days == 3 and sell == [SYMBOL]}
    finally:
        store.close()
def run_identity() -> dict:
    saved, resolved = [], []
    with tempfile.TemporaryDirectory(prefix="ddup-architecture-") as d:
        for w in (1.0, 2.0):
            strat = build_strategy(AgeExit, {"benchmark": ""},
                                   factor_specs=[{"factor": "probe", "weight": w}],
                                   factor_library={"probe": {"expr": "close_hfq"}})
            path = str(Path(d) / f"run-{w}.duckdb")
            Engine(strat, DataProvider(SyntheticBackend(DAYS)), db_path=path).run(DAYS[0], DAYS[-1])
            with database.connect_result_db(path, read_only=True) as conn:
                saved.append(json.loads(conn.execute("SELECT config_json FROM runs").fetchone()[0]))
            resolved.append(strat.FACTOR_SPECS[0]["weight"])
    ws = [m["factor_specs"][0]["weight"] if (m := c.get("_run_manifest")) else None for c in saved]
    return {"resolved_weights": resolved, "saved_config_equal": saved[0] == saved[1],
            "saved_config_keys": sorted(saved[0]), "desired_identity_distinguishes_specs": True,
            "recorded_weights": ws, "contract_satisfied": ws == resolved and saved[0] != saved[1]}
def breadth_work() -> dict:
    dates, sizes, compute = pd.bdate_range("2024-06-03", periods=12).strftime(
        "%Y%m%d").tolist(), [], factor_library.compute_factors
    def observe(names, frame, lib):
        sizes.append(len(frame))
        return compute(names, frame, lib)
    with patch.object(factor_library, "compute_factors", side_effect=observe):
        res = factor_library.compute_breadth("probe", SyntheticBackend(dates),
                                             {"probe": {"expr": "mean(close_hfq)"}},
                                             dates[0], dates[-1], chunk_days=4)
    return {"unique_input_rows": 12, "materialized_rows_per_chunk": sizes,
            "total_materialized_rows": sum(sizes),
            "all_daily_values_equal_expected_10": bool((res == 10.0).all())}

if __name__ == "__main__":
    print(json.dumps({"live_gap": live_gap(), "run_identity": run_identity(),
                      "breadth_work": breadth_work()}, ensure_ascii=False, indent=2))
