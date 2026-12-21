"""Multi-run backtest comparison CLI."""

import argparse
import sys

from research.report import build_compare_table, generate_compare_report, load_runs


def main() -> int:
    p = argparse.ArgumentParser(description="Compare multiple runs in a result DB")
    p.add_argument("db", help="回测结果库路径")
    p.add_argument("--runs", default=None, help="逗号分隔 run_id")
    p.add_argument("--html", default=None, help="对比 HTML 报告路径")
    args = p.parse_args()

    try:
        run_ids = [int(x) for x in args.runs.split(",")] if args.runs else None
    except ValueError:
        print(f"--runs 必须是逗号分隔的整数 run_id，实际: {args.runs!r}", file=sys.stderr)
        return 2
    runs = load_runs(args.db, run_ids)
    if run_ids:
        found = {r["meta"]["run_id"] for r in runs}
        if missing := [rid for rid in run_ids if rid not in found]:
            for rid in missing:
                print(f"run {rid} 不存在", file=sys.stderr)
            return 1
    if len(runs) < 2:
        print("对比至少需要 2 个 run", file=sys.stderr)
        return 1

    header, rows = build_compare_table(runs)
    widths = [max(len(h), *(len(r[i]) for r in rows)) for i, h in enumerate(header)]
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(header))
    print(line + "\n" + "-" * len(line))
    for r in rows:
        print("  ".join(c.ljust(widths[i]) for i, c in enumerate(r)))

    if args.html:
        try:
            generate_compare_report(args.db, args.html, run_ids)
        except (FileNotFoundError, IsADirectoryError, PermissionError) as e:
            print(f"错误: 无法写对比报告 {args.html!r}: {e}", file=sys.stderr)
            return 1
        print(f"html: {args.html}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
