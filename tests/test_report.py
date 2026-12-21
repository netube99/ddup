"""research.report 与 scripts/compare.py 报告生成测试。"""

import subprocess
import sys
from dataclasses import dataclass

from btcore.database import init_backtest_db, write_daily, write_run, write_run_stats, write_trade
from btcore.stats import calculate_statistics
from research.report import (
    build_compare_table,
    generate_compare_report,
    generate_report,
    generate_report_from_db,
    load_runs,
)
from tests.test_stats import SAMPLE_TRADES, make_account_daily, make_trades


@dataclass
class FakeTrade:
    date: str = "20240603"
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
    net_amount: float = -1001.55
    reason: str = "MANUAL"


def make_result():
    adf = make_account_daily([1e6, 1.01e6, 1.005e6, 1.02e6, 1.03e6], n_holdings=[0, 2, 2, 3, 3])
    tdf = make_trades(SAMPLE_TRADES)
    return {"account_daily": adf, "trade_log": tdf, "statistics": calculate_statistics(adf, tdf)}


def _seed_db(db_path: str, with_stats: bool = True) -> None:
    with init_backtest_db(db_path) as c:
        for k, s in enumerate(("s1", "s2")):
            rid = write_run(c, created_at="2024-06-01", strategy=s, start_date="20240603",
                            end_date="20240607", initial_capital=1e6, config_json="{}",
                            status="completed")
            for i in range(5):
                v = 1e6 + 1e4 * (i + k)
                write_daily(c, rid, f"202406{3 + i:02d}", v / 2, v, 0.0, 0.0, 1e6, n_holdings=2)
            write_trade(c, rid, FakeTrade())
            if with_stats:
                write_run_stats(c, rid, {"total_return": 0.01 * (k + 1)})
        c.commit()


def test_generate_report_annotations(tmp_path):
    res = make_result()
    res["statistics"].update(max_dd_unrecovered=True, max_drawdown_recovery_days=4)
    res["statistics"]["round_trip"]["summary"].update(
        total_dividend_received=100.0, total_dividend_accrued=250.0)
    out = tmp_path / "report.html"
    generate_report(res, str(out))
    text = out.read_text("utf-8")
    assert all(m in text for m in (
        "核心指标", "净值曲线", "回撤曲线", "交易磨损", "持仓管理复杂度", "往返交易汇总",
        "个股盈亏贡献", "成交明细", "<svg", "AAA", "未修复（距结束 4 日）",
        "含期末未平仓 lot", "250.00", "100.00"))


def test_db_report_recompute_compare_and_missing_run(tmp_path):
    db, db_ns = str(tmp_path / "r.db"), str(tmp_path / "ns.db")
    _seed_db(db)
    _seed_db(db_ns, with_stats=False)
    out_r, out_c = tmp_path / "from_db.html", tmp_path / "cmp.html"
    generate_report_from_db(db, str(out_r))
    assert "核心指标" in (t := out_r.read_text("utf-8")) and "run 2" in t
    runs_ns = load_runs(db_ns)
    assert len(runs_ns) == 2 and all(
        {"total_return", "trading_friction"} <= set(r["statistics"]) for r in runs_ns)
    header, rows = build_compare_table(load_runs(db))
    assert header[0] == "指标" and len(header) == 3
    assert {"总收益率", "总交易成本"} <= {r[0] for r in rows}
    generate_compare_report(db, str(out_c))
    assert all(m in out_c.read_text("utf-8") for m in ("多 run 对比报告", "归一化净值对比", "<svg"))
    r = subprocess.run([sys.executable, "scripts/compare.py", db, "--runs", "1,99"],
                       capture_output=True, text=True)
    assert r.returncode == 1 and "run 99 不存在" in r.stderr
