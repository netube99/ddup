#!/usr/bin/env python3
"""Trade decision replay CLI (thin wrapper over research/replay.py)."""

import argparse
import sys

from research.replay import run_replay


def main() -> int:
    p = argparse.ArgumentParser(description="回放回测交易决策")
    p.add_argument("db", help="result.duckdb 路径")
    p.add_argument("--run-id", type=int, default=None)
    p.add_argument("--symbol")
    p.add_argument("--date")
    p.add_argument("--list-symbols", action="store_true")
    args = p.parse_args()
    return run_replay(args.db, args.run_id, symbol=args.symbol,
                      date=args.date, list_symbols=args.list_symbols)


if __name__ == "__main__":
    sys.exit(main())
