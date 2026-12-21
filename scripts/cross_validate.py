"""Cross-validation CLI (thin wrapper over research/cross_validate.py)."""

import argparse
import json
import sys

from research.cross_validate import load_backtest, validate_daily, validate_trades

_METRICS = (
    ("total_return", "总收益率"), ("annualized_return", "年化收益率"),
    ("max_drawdown", "最大回撤"), ("sharpe", "夏普比率"),
    ("calmar", "Calmar 比率"), ("win_rate", "日胜率"),
)


def _section(title: str, issues: list[str], notes: list[str]) -> None:
    print(f"\n{'=' * 60}\n{title}\n{'=' * 60}")
    print("\n".join([*(f"  [INFO] {n}" for n in notes), *(f"  [WARN] {i}" for i in issues)]))


def main() -> int:
    p = argparse.ArgumentParser(description="回测结果交叉验证")
    p.add_argument("db_path")
    p.add_argument("--run-id", type=int)
    p.add_argument("--strategy", default="")
    p.add_argument("--capital", type=float, default=0)
    args = p.parse_args()
    try:
        trades, daily, stats, config, info = load_backtest(args.db_path, args.run_id)
    except Exception as e:
        print(f"ERROR: 加载回测结果失败: {e}")
        return 1
    print(f"Run #{info['run_id']}: {info['strategy']} "
          f"({info['start_date']} ~ {info['end_date']})")
    t_iss, t_notes = validate_trades(trades, config, args.strategy, args.capital, stats=stats)
    _section("交易验证", t_iss, t_notes)
    a_iss, a_notes = validate_daily(daily, config)
    _section("账户验证", a_iss, a_notes)
    if stats:
        print(f"\n{'=' * 60}\n统计指标\n{'=' * 60}")
        for key, label in _METRICS:
            if key in stats:
                v = stats[key]
                print(f"  {label}: {v:.4f}" if isinstance(v, float) else f"  {label}: {v}")
        avg_h = stats.get("round_trip", {}).get("summary", {}).get("avg_holding_days")
        if avg_h is not None:
            print(f"  平均持有天数: {float(avg_h):.2f}")
        for fk, fv in stats.get("trading_friction", {}).items():
            if isinstance(fv, (float, dict)):
                s = f"{fv:.4f}" if isinstance(fv, float) else json.dumps(fv, ensure_ascii=False)
                print(f"    {fk}: {s}")
    all_iss = t_iss + a_iss
    if all_iss:
        print(f"\n发现 {len(all_iss)} 个问题:\n"
              + "\n".join(f"  {i}. {x}" for i, x in enumerate(all_iss, 1)))
    else:
        print("\n验证通过: 未发现异常")
    return len(all_iss)


if __name__ == "__main__":
    sys.exit(main())
