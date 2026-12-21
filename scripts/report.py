"""Generate a single-run HTML report from a backtest result DB."""

import argparse
import sys

from research.report import generate_report_from_db


def main() -> int:
    p = argparse.ArgumentParser(description="Generate single-run HTML report from result DB")
    p.add_argument("db", help="回测结果库路径")
    p.add_argument("--run-id", type=int, default=None, help="run_id（缺省取最新）")
    p.add_argument("--out", required=True, help="HTML 报告输出路径")
    args = p.parse_args()
    try:
        generate_report_from_db(args.db, args.out, run_id=args.run_id)
    except (FileNotFoundError, IsADirectoryError, PermissionError) as e:
        print(f"错误: 无法写报告 {args.out!r}: {e}", file=sys.stderr)
        return 1
    print(f"report: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
