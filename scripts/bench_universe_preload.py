"""Benchmark index-union preload cropping vs full-market preload."""

import argparse
import sys
import time
from datetime import date, timedelta

from btcore.engine import Engine
from btcore.filters import resolve_index_universe
from btcore.strategy_loader import load_strategy
from research import cli_common
from strategies.examples.rolling_ranker import RollingRanker

INDEX_CODES = ["000300.SH", "000905.SH", "000852.SH"]


def bench_load(backend, symbols: list[str] | None, start: str, end: str):
    lookback = (date.fromisoformat(start) - timedelta(days=365)).strftime("%Y%m%d")
    t0 = time.perf_counter()
    df = backend.query_bars(symbols, lookback, end)
    mem = df.memory_usage(deep=True).sum() / 1024**2
    return len(df), df.index.get_level_values("symbol").nunique(), time.perf_counter() - t0, mem


class RollingRankerCropped(RollingRanker):
    def get_universe(self, provider, start: str, end: str) -> list[str]:
        return resolve_index_universe(provider.backend, INDEX_CODES, start, end)


def bench_engine(yaml_path: str, start: str, end: str, cropped: bool) -> float:
    strategy = load_strategy(yaml_path)
    if cropped:
        strategy.__class__ = RollingRankerCropped
    provider = cli_common.make_provider()
    try:
        t0 = time.perf_counter()
        Engine(strategy, provider, db_path=None).run(start, end)
        return time.perf_counter() - t0
    finally:
        provider.backend.close()


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--yaml", default="strategies/examples/rolling_ranker/config.yaml")
    p.add_argument("--start", required=True)
    p.add_argument("--end", required=True)
    p.add_argument("--skip-load", action="store_true")
    p.add_argument("--skip-engine", action="store_true")
    args = p.parse_args()
    symbols = None
    if not (args.skip_load and args.skip_engine):
        provider = cli_common.make_provider()
        try:
            symbols = resolve_index_universe(provider.backend, INDEX_CODES, args.start, args.end)
        finally:
            provider.backend.close()
        if symbols is None:
            print(f"错误: 指数 {INDEX_CODES} 无成分快照，成分并集基准不可用", file=sys.stderr)
            return 1
    if not args.skip_load:
        backend = cli_common.make_provider().backend
        try:
            print(f"指数成分并集: {len(symbols)} 只", flush=True)
            bench_load(backend, None, args.start, args.end)
            for label, syms in [("全市场", None), ("成分并集", symbols)]:
                rows, nsym, t, mem = bench_load(backend, syms, args.start, args.end)
                print(f"  preload[{label}]: {rows:>9,} 行 / {nsym:>5} 只 / "
                      f"{t:6.2f}s / {mem:7.1f}MB", flush=True)
        finally:
            backend.close()
    if not args.skip_engine:
        for rnd in (1, 2):
            for label, cropped in [("全市场", False), ("成分并集", True)]:
                dt = bench_engine(args.yaml, args.start, args.end, cropped)
                print(f"  engine[{label}] 第{rnd}次: {dt:6.2f}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
