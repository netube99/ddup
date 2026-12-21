#!/usr/bin/env python3
"""Export Brinson attribution data to local parquet files."""

import argparse
import os
import sys

from btcore.database import connect_result_db
from btcore.generic_sql import connect_market_db
from research.attribution import _load_bars_for_symbols


def main() -> int:
    p = argparse.ArgumentParser(description="导出 Brinson 归因数据")
    p.add_argument("provider_db")
    p.add_argument("--out", default="brinson_data")
    p.add_argument("--index", default="000300.SH")
    p.add_argument("--start", default=None)
    p.add_argument("--end", default=None)
    p.add_argument("--result-db", default=None)
    args = p.parse_args()
    if bool(args.start) != bool(args.end):
        p.error("--start 与 --end 必须同时给出")
    if args.result_db and not args.start:
        p.error("--result-db 需要同时提供 --start/--end 才能导出 bars.parquet")

    dsql = " AND trade_date BETWEEN ? AND ?" if args.start else ""
    dp = [args.start, args.end] if args.start else []
    os.makedirs(args.out, exist_ok=True)
    with connect_market_db(args.provider_db) as conn:
        weights = conn.execute(
            "SELECT iw.trade_date, im.l1_name, SUM(iw.weight) AS weight "
            "FROM index_weight iw JOIN index_member_all im ON iw.con_code = im.ts_code "
            f"WHERE iw.index_code = ?{dsql} GROUP BY iw.trade_date, im.l1_name",
            [args.index, *dp],
        ).df()
        if weights.empty:
            print(f"错误: index_weight 无 {args.index} 数据", file=sys.stderr)
            return 1
        imap = conn.execute("SELECT ts_code, l1_name FROM index_member_all").df()
        imap.to_parquet(f"{args.out}/industry_map.parquet", index=False)
        l1 = [r[0] for r in conn.execute(
            "SELECT DISTINCT l1_code FROM index_member_all "
            "WHERE l1_code IS NOT NULL AND l1_code != ''"
        ).fetchall()]
        if not l1:
            print("错误: index_member_all 无 l1_code", file=sys.stderr)
            return 1
        ph = ",".join("?" * len(l1))
        sw = conn.execute(
            f"SELECT trade_date, ts_code, name, pct_change FROM sw_daily "
            f"WHERE ts_code IN ({ph}){dsql} ORDER BY trade_date, ts_code", [*l1, *dp],
        ).df().drop_duplicates(subset=["trade_date", "name"], keep="first")
        sw["pct_change"] = sw["pct_change"].astype(float) / 100
        sw.pivot(index="trade_date", columns="name", values="pct_change").to_parquet(
            f"{args.out}/sw_returns.parquet")
        bw = weights.pivot(index="trade_date", columns="l1_name", values="weight")
        bw.div(bw.sum(axis=1), axis=0).to_parquet(f"{args.out}/benchmark_weights.parquet")
        if args.result_db:
            with connect_result_db(args.result_db, read_only=True) as bt:
                syms = [r[0] for r in bt.execute(
                    "SELECT DISTINCT symbol FROM trade_log WHERE date >= ? AND date <= ?",
                    [args.start, args.end],
                ).fetchall()]
            if syms:
                _load_bars_for_symbols(conn, syms, args.start, args.end).to_parquet(
                    f"{args.out}/bars.parquet")
            else:
                print("警告: 结果库区间内无交易，跳过 bars.parquet")
    print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
