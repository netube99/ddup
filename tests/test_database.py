"""btcore.database 读写与事务契约测试。"""

from dataclasses import dataclass

import numpy as np
import pytest

from btcore.database import (
    init_backtest_db,
    read_run_data,
    read_runs,
    transaction,
    update_run_status,
    write_daily,
    write_holdings,
    write_run,
    write_run_stats,
    write_trade,
    write_trades,
)
from tests.conftest import make_account, make_holding


@dataclass
class FakeTrade:
    date: str = "20240601"
    symbol: str = "000001.SZ"
    side: str = "BUY"
    trigger: str = "MANUAL"
    price: float = 10.0
    shares: int = 100
    turnover: float = 1000.0
    commission: float = 1.5
    stamp_tax: float = 0.0
    transfer_fee: float = 0.01
    slippage_amount: float = 0.04
    net_amount: float = 1001.55
    reason: str = "MANUAL"


def _run(conn, strategy: str = "test") -> int:
    return write_run(conn, created_at="2024-06-01", strategy=strategy, start_date="20240601",
                     end_date="20240605", initial_capital=1000000.0, config_json="{}",
                     status="running")


def test_schema_writes_stats_and_rollback():
    with init_backtest_db(":memory:") as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables").fetchall()}
        assert {"runs", "account_daily", "holdings", "trade_log",
                "debug_snapshots", "ml_predictions"} <= tables
        rid, rid2 = _run(conn), _run(conn)
        assert (rid, rid2) == (1, 2)
        assert conn.execute("SELECT strategy, status FROM runs WHERE run_id=?",
                            (rid,)).fetchone() == ("test", "running")
        update_run_status(conn, rid, "completed")
        assert conn.execute("SELECT status FROM runs WHERE run_id=?",
                            (rid,)).fetchone() == ("completed",)
        with pytest.raises(RuntimeError, match="boom"), transaction(conn):
            write_daily(conn, rid, "20240601", 1.0, 1.0, 0.0, 0.0, 1.0)
            raise RuntimeError("boom")
        assert conn.execute("SELECT COUNT(*) FROM account_daily").fetchone()[0] == 0
        with transaction(conn):
            write_daily(conn, rid, "20240601", 950000.0, 1000000.0, 500.0, 500.0, 1000000.0)
        assert conn.execute("SELECT cash, total_value FROM account_daily"
                            " WHERE run_id=? AND date='20240601'", (rid,)
                            ).fetchone() == (950000.0, 1000000.0)
        h = make_holding(shares=100, entry_date="20240601", last_price=10.5,
                         conditions=[{"type": "STOP_LOSS", "price": 9.0}])
        write_holdings(conn, make_account(cash=100_000.0, holdings={"000001.SZ": h}))
        assert conn.execute("SELECT shares FROM holdings WHERE symbol='000001.SZ'").fetchone() == (
            100,)
        write_trade(conn, rid, FakeTrade())
        assert conn.execute("SELECT run_id, side, price FROM trade_log"
                            " WHERE symbol='000001.SZ'").fetchone() == (rid, "BUY", 10.0)
        write_trades(conn, rid, [FakeTrade(date="20240601"),
                                 FakeTrade(date="20240602", side="SELL")])
        rows = conn.execute("SELECT id, date, side FROM trade_log ORDER BY id").fetchall()
        assert [(r[1], r[2]) for r in rows[1:]] == [("20240601", "BUY"), ("20240602", "SELL")]
        assert rows[1][0] < rows[2][0]
        adf, tdf, st = read_run_data(conn, rid2)
        assert adf.empty and tdf.empty and st is None and list(read_runs(conn)["run_id"]) == [
            rid, rid2]
        write_run_stats(conn, rid, {"total_return": np.float64(0.123), "trade_count": np.int64(7),
                                    "nested": {"sharpe": np.float64(1.5)}})
        adf2, _, st2 = read_run_data(conn, rid)
        assert len(adf2) == 1
        assert (st2["total_return"], st2["trade_count"], st2["nested"]["sharpe"]) == (
            0.123, 7, 1.5)


def test_multi_run_accumulate(tmp_path):
    db = str(tmp_path / "multi.duckdb")
    with init_backtest_db(db) as c1:
        r1 = _run(c1, "s1")
        write_trade(c1, r1, FakeTrade(date="20240601"))
        update_run_status(c1, r1, "completed")
        c1.commit()
    with init_backtest_db(db) as c2:
        r2 = _run(c2, "s2")
        write_trade(c2, r2, FakeTrade(date="20240603"))
        c2.commit()
        assert r1 != r2 and c2.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 2
        assert c2.execute("SELECT COUNT(*) FROM trade_log").fetchone()[0] == 2
        for rid, d in ((r1, "20240601"), (r2, "20240603")):
            assert [r[0] for r in c2.execute(
                "SELECT date FROM trade_log WHERE run_id=? ORDER BY id", (rid,)).fetchall()] == [d]
