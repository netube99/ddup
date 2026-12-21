"""交易回放 — 从结果库加载 debug_snapshots 并输出决策上下文。"""

import json
import sys

import duckdb

from btcore import database
from research.cli_common import latest_run_id

_FACTOR_EXCLUDE = {
    "open", "high", "low", "close", "vol", "adj_factor", "pre_close", "up_limit", "down_limit",
    "open_hfq", "high_hfq", "low_hfq", "close_hfq", "pct_chg", "amount", "trade_date",
}


def resolve_run_id(conn: duckdb.DuckDBPyConnection, run_id: int | None) -> int:
    """解析 run_id：显式值校验存在，缺省取最新；异常抛 ValueError。"""
    if run_id is not None:
        try:
            row = conn.execute("SELECT 1 FROM runs WHERE run_id = ?", [run_id]).fetchone()
        except duckdb.CatalogException:
            row = None
        if row is None:
            raise ValueError(f"run {run_id} 不存在")
        return run_id
    try:
        rid = latest_run_id(conn)
    except duckdb.CatalogException:
        rid = None
    if rid is None:
        raise ValueError("结果库中无 run 记录")
    return rid


def load_snapshots(conn, run_id: int, date: str | None = None) -> list[tuple[str, dict]]:
    """按 run_id（可选 date 过滤）读取快照，返回 [(date, snapshot_dict)] 升序。"""
    sql = "SELECT date, snapshot_json FROM debug_snapshots WHERE run_id = ?"
    params: list = [run_id, date] if date else [run_id]
    sql += (" AND date = ?" if date else "") + " ORDER BY date"
    return [(d, json.loads(s)) for d, s in conn.execute(sql, params).fetchall()]


def day_symbols(snap: dict) -> list[str]:
    """快照当日涉及的 symbol（bars_subset ∪ holdings_detail，排序去重）。"""
    return sorted(set(snap.get("bars_subset", {})) | set(snap.get("holdings_detail", {})))


def format_day(snap: dict, symbol: str | None = None) -> list[str]:
    """单日快照格式化为文本行（symbol 过滤无匹配时返回空列表）。"""
    bars, holdings = snap.get("bars_subset", {}), snap.get("holdings_detail", {})
    if symbol and symbol not in (set(bars) | set(holdings)):
        return []
    acct, pend = snap["account"], snap.get("pending", {})
    lines = [
        f"=== {snap['date']} ===",
        f"账户: cash={acct['cash']:.0f} total={acct['total_value']:.0f} "
        f"holdings={acct['n_holdings']}",
        *(f"  {lbl}: {pend[k]}" for k, lbl in (("buy", "BUY"), ("sell", "SELL")) if pend.get(k)),
    ]
    if pend.get("buy_conditions"):
        lines.append(f"  BUY_COND: {[c['symbol'] for c in pend['buy_conditions']]}")
    for sym, h in holdings.items():
        bar = bars.get(sym, {})
        fkeys = [k for k in bar if k not in _FACTOR_EXCLUDE][:5]
        fstr = ", ".join(f"{k}={bar.get(k)}" for k in fkeys)
        lines.append(f"  {sym}: shares={h['shares']} entry={h['entry_price']} "
                     f"days={h['holding_days']} close={bar.get('close')} {fstr}")
    return lines


def run_replay(db_path: str, run_id: int | None = None, *, symbol: str | None = None,
               date: str | None = None, list_symbols: bool = False) -> int:
    """回放输出到 stdout；0 = 成功，1 = 无 run / 无匹配快照 / 库不可读。"""
    try:
        conn = database.connect_result_db(db_path, read_only=True)
    except (duckdb.Error, ValueError) as e:
        print(f"无法打开结果库 {db_path}: {e}", file=sys.stderr)
        return 1
    try:
        try:
            rid = resolve_run_id(conn, run_id)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1
        matched = 0
        for d, snap in load_snapshots(conn, rid, date=date):
            if list_symbols:
                print(f"[{d}] {', '.join(day_symbols(snap))}")
                matched += 1
            elif lines := format_day(snap, symbol=symbol):
                print("\n".join(lines) + "\n")
                matched += 1
        if not matched:
            print("无匹配快照", file=sys.stderr)
            return 1
    finally:
        conn.close()
    return 0
