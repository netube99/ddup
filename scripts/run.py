"""Single-strategy backtest CLI."""

import argparse
import sys
from pathlib import Path

import yaml

from btcore.engine import Engine
from btcore.strategy_loader import load_strategy
from research import cli_common
from research.report import generate_report


def _print_stats(stats: dict, indent: int = 2) -> None:
    pad = " " * indent
    for key, val in stats.items():
        if isinstance(val, dict):
            print(f"{pad}{key}:")
            _print_stats(val, indent + 2)
        else:
            print(f"{pad}{key}: {val:.4f}" if isinstance(val, float) else f"{pad}{key}: {val}")


def main() -> int:
    p = argparse.ArgumentParser(description="Run a YAML strategy backtest")
    p.add_argument("yaml", help="策略 YAML 文件路径")
    p.add_argument("--start", required=True, help="回测开始日期 YYYYMMDD")
    p.add_argument("--end", required=True, help="回测结束日期 YYYYMMDD")
    p.add_argument("--capital", type=float, default=None, help="初始资金")
    p.add_argument("--out", default=None, help="回测结果库路径")
    p.add_argument("--report", nargs="?", const="auto", default="auto", help="HTML 报告路径")
    p.add_argument("--no-report", action="store_true", help="不生成报告")
    args = p.parse_args()

    if (msg := cli_common.validate_date_range(args.start, args.end)) is not None:
        return cli_common.fail(msg)
    if not Path(args.yaml).is_file():
        return cli_common.fail(f"策略 YAML 不存在: {args.yaml}")
    try:
        strategy = load_strategy(args.yaml)
    except FileNotFoundError as exc:
        return cli_common.fail(f"文件不存在: {exc.filename or exc}")
    except yaml.YAMLError as exc:
        return cli_common.fail(f"策略 YAML 解析失败 ({args.yaml}): {exc}")
    except ValueError as exc:
        return cli_common.fail(f"策略配置错误 ({args.yaml}): {exc}")

    provider = cli_common.make_provider()
    if args.out:
        Path(args.out).resolve().parent.mkdir(parents=True, exist_ok=True)
    try:
        result = Engine(strategy, provider, initial_capital=args.capital, db_path=args.out).run(
            args.start, args.end
        )
        print(f"\n=== {strategy.__class__.__name__} {args.start} ~ {args.end} ===")
        _print_stats(result["statistics"])
        print(f"  trades: {len(result['trade_log'])}")
        if not args.no_report:
            if args.report == "auto":
                rdir = Path(args.yaml).resolve().parent / "reports"
                rdir.mkdir(exist_ok=True)
                rpath = rdir / f"{Path(args.yaml).stem}_{args.start}_{args.end}.html"
            else:
                rpath = Path(args.report)
            try:
                generate_report(result, str(rpath),
                                title=f"{strategy.__class__.__name__} {args.start} ~ {args.end}")
            except (FileNotFoundError, IsADirectoryError, PermissionError) as e:
                return cli_common.fail(f"无法写报告 {str(rpath)!r}: {e}")
            print(f"  report: {rpath}")
    finally:
        provider.backend.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
