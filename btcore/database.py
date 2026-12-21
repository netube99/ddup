"""DuckDB 结果库初始化、事务管理与读写接口。"""

import datetime
import json
import math
import os
from contextlib import contextmanager

import duckdb
import pandas as pd

_DUCKDB_MAGIC, _DUCKDB_MAGIC_OFFSET = b"DUCK", 8
SCHEMA_SQL = """CREATE SEQUENCE IF NOT EXISTS runs_run_id_seq;
CREATE TABLE IF NOT EXISTS runs (run_id BIGINT PRIMARY KEY DEFAULT nextval('runs_run_id_seq'),
    created_at VARCHAR, strategy VARCHAR, start_date VARCHAR, end_date VARCHAR,
    initial_capital DOUBLE, config_json VARCHAR, status VARCHAR, stats_json VARCHAR);
CREATE TABLE IF NOT EXISTS account_daily (run_id BIGINT NOT NULL, date VARCHAR NOT NULL,
    cash DOUBLE NOT NULL, total_value DOUBLE NOT NULL, daily_pnl DOUBLE NOT NULL DEFAULT 0,
    cumulative_pnl DOUBLE NOT NULL DEFAULT 0, initial_capital DOUBLE NOT NULL,
    n_holdings BIGINT NOT NULL DEFAULT 0, PRIMARY KEY (run_id, date));
CREATE INDEX IF NOT EXISTS idx_account_daily_date ON account_daily(date);
CREATE TABLE IF NOT EXISTS holdings (symbol VARCHAR PRIMARY KEY, entry_date VARCHAR NOT NULL,
    entry_price DOUBLE NOT NULL, shares BIGINT NOT NULL, cost DOUBLE NOT NULL,
    conditions_json VARCHAR NOT NULL DEFAULT '[]', last_price DOUBLE NOT NULL DEFAULT 0,
    holding_days BIGINT NOT NULL DEFAULT 0, updated_at VARCHAR);
CREATE SEQUENCE IF NOT EXISTS trade_log_id_seq;
CREATE TABLE IF NOT EXISTS trade_log (id BIGINT PRIMARY KEY DEFAULT nextval('trade_log_id_seq'),
    run_id BIGINT NOT NULL, date VARCHAR NOT NULL, symbol VARCHAR NOT NULL, side VARCHAR NOT NULL,
    trigger VARCHAR NOT NULL, price DOUBLE NOT NULL, shares BIGINT NOT NULL,
    turnover DOUBLE NOT NULL, commission DOUBLE NOT NULL, stamp_tax DOUBLE NOT NULL DEFAULT 0,
    transfer_fee DOUBLE NOT NULL DEFAULT 0, slippage_amount DOUBLE NOT NULL DEFAULT 0,
    net_amount DOUBLE NOT NULL DEFAULT 0, reason VARCHAR NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_trade_log_date ON trade_log(date);
CREATE INDEX IF NOT EXISTS idx_trade_log_symbol ON trade_log(symbol);
CREATE INDEX IF NOT EXISTS idx_trade_log_run ON trade_log(run_id);
CREATE TABLE IF NOT EXISTS debug_snapshots (run_id BIGINT NOT NULL, date VARCHAR NOT NULL,
    snapshot_json VARCHAR NOT NULL, PRIMARY KEY (run_id, date));
CREATE TABLE IF NOT EXISTS ml_predictions (run_id BIGINT NOT NULL, date VARCHAR NOT NULL,
    symbol VARCHAR NOT NULL, model VARCHAR NOT NULL, score DOUBLE NOT NULL,
    PRIMARY KEY (run_id, date, symbol, model));
CREATE INDEX IF NOT EXISTS idx_ml_predictions_run ON ml_predictions(run_id);"""
_RUN_COLS = ("created_at", "strategy", "start_date", "end_date",
             "initial_capital", "config_json", "status")
_TRADE_COLS = ("date", "symbol", "side", "trigger", "price", "shares", "turnover", "commission",
               "stamp_tax", "transfer_fee", "slippage_amount", "net_amount", "reason")
_INSERT_TRADE_SQL = (f"INSERT INTO trade_log (run_id, {', '.join(_TRADE_COLS)})"
                     f" VALUES ({', '.join('?' * (len(_TRADE_COLS) + 1))})")


def assert_duckdb_file(path: str, kind: str = "数据库") -> None:
    """校验文件头为 DuckDB 魔数，拒绝旧格式或非 DuckDB 文件。"""
    if not path or path == ":memory:" or not os.path.exists(path):
        return
    with open(path, "rb") as f:
        hdr = f.read(_DUCKDB_MAGIC_OFFSET + len(_DUCKDB_MAGIC))
    if hdr[_DUCKDB_MAGIC_OFFSET:_DUCKDB_MAGIC_OFFSET + len(_DUCKDB_MAGIC)] != _DUCKDB_MAGIC:
        raise ValueError(f"{kind} {path} 不是 DuckDB 格式（SQLite 等旧格式已不再支持）："
                         "请删除旧文件后用当前 CLI 重新生成")


def connect_result_db(path: str, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    """打开结果库连接；内存库不支持 read_only。"""
    if read_only and path == ":memory:":
        raise ValueError("内存结果库不支持 read_only（DuckDB 内存库无跨连接共享语义）")
    assert_duckdb_file(path, "结果库")
    return duckdb.connect(path, read_only=read_only)


@contextmanager
def transaction(conn: duckdb.DuckDBPyConnection):
    """显式 DuckDB 事务上下文：成功 commit，异常 rollback。"""
    conn.begin()
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def init_backtest_db(path: str) -> duckdb.DuckDBPyConnection:
    """初始化多 run 回测库并清空瞬态 holdings 快照表。"""
    assert_duckdb_file(path, "结果库")
    conn = duckdb.connect(path)
    conn.execute(SCHEMA_SQL + "\nDELETE FROM holdings")
    return conn


def write_run(conn: duckdb.DuckDBPyConnection, run_id: int | None = None, **kwargs) -> int:
    """写入 runs 行并返回 run_id；支持显式 run_id 或 sequence 自动分配。"""
    cols = _RUN_COLS if run_id is None else ("run_id", *_RUN_COLS)
    vals = [*([] if run_id is None else [run_id]), *(kwargs[c] for c in _RUN_COLS)]
    ph = ", ".join("?" * len(cols))
    return int(conn.execute(
        f"INSERT INTO runs ({', '.join(cols)}) VALUES ({ph}) RETURNING run_id", vals).fetchone()[0])


def write_daily(conn: duckdb.DuckDBPyConnection, run_id: int, date: str, cash: float,
                total_value: float, daily_pnl: float, cumulative_pnl: float,
                initial_capital: float, n_holdings: int = 0) -> None:
    """写入每日账户净值快照。"""
    conn.execute(
        "INSERT OR REPLACE INTO account_daily (run_id, date, cash, total_value, daily_pnl,"
        " cumulative_pnl, initial_capital, n_holdings) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, date, cash, total_value, daily_pnl, cumulative_pnl, initial_capital, n_holdings))


def write_holdings(conn: duckdb.DuckDBPyConnection, account) -> None:
    """全量覆盖写入当前持仓快照表。"""
    conn.execute("DELETE FROM holdings")
    ts = datetime.datetime.now().isoformat()
    if rows := [(s, h.entry_date, h.entry_price, h.shares, h.cost,
                 json.dumps(h.conditions, default=str), h.last_price, h.holding_days, ts)
                for s, h in account.holdings.items()]:
        conn.executemany(
            "INSERT INTO holdings (symbol, entry_date, entry_price, shares, cost,"
            " conditions_json, last_price, holding_days, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)


def trade_row(run_id: int, trade) -> tuple:
    """将成交对象转换为 trade_log 插入元组。"""
    return (run_id, *(getattr(trade, col) for col in _TRADE_COLS))


def write_trade(conn: duckdb.DuckDBPyConnection, run_id: int, trade) -> None:
    """写入单笔成交记录。"""
    conn.execute(_INSERT_TRADE_SQL, trade_row(run_id, trade))


def write_trades(conn: duckdb.DuckDBPyConnection, run_id: int, trades) -> None:
    """批量写入成交记录（由调用方管理事务边界）。"""
    if rows := [trade_row(run_id, t) for t in trades]:
        conn.executemany(_INSERT_TRADE_SQL, rows)


def update_run_status(conn: duckdb.DuckDBPyConnection, run_id: int, status: str) -> None:
    """更新指定 run 的状态字段。"""
    conn.execute("UPDATE runs SET status = ? WHERE run_id = ?", (status, run_id))


def write_run_stats(conn: duckdb.DuckDBPyConnection, run_id: int, stats: dict) -> None:
    """将统计结果 dict 序列化写入 runs.stats_json。"""
    payload = json.dumps(stats, default=lambda o: o.item() if hasattr(o, "item") else str(o))
    conn.execute("UPDATE runs SET stats_json = ? WHERE run_id = ?", (payload, run_id))


def read_runs(conn: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """按 run_id 升序读取 runs 全表。"""
    return conn.execute("SELECT * FROM runs ORDER BY run_id").df()


def read_run_data(conn: duckdb.DuckDBPyConnection, run_id: int):
    """读取单个 run 的 (account_daily, trade_log, stats_dict | None)。"""
    q = "SELECT * FROM {} WHERE run_id = ? ORDER BY {}"
    daily = conn.execute(q.format("account_daily", "date"), [run_id]).df()
    trades = conn.execute(q.format("trade_log", "date, id"), [run_id]).df()
    row = conn.execute("SELECT stats_json FROM runs WHERE run_id = ?", [run_id]).fetchone()
    return daily, trades, (json.loads(row[0]) if row and row[0] else None)


def write_ml_predictions(conn: duckdb.DuckDBPyConnection, run_id: int, date: str,
                         rows: list[tuple]) -> None:
    """批量写入非空 ML 分数：rows = [(model, symbol, score), ...]。"""
    if valid := [(run_id, date, sym, model, score) for model, sym, score in rows
                 if score is not None and not (isinstance(score, float) and math.isnan(score))]:
        conn.executemany("INSERT OR REPLACE INTO ml_predictions"
                         " (run_id, date, symbol, model, score) VALUES (?, ?, ?, ?, ?)", valid)


def write_debug_snapshot(conn: duckdb.DuckDBPyConnection, run_id: int, date: str,
                         snapshot: dict) -> None:
    """写入每日调试快照 JSON。"""
    conn.execute("INSERT OR REPLACE INTO debug_snapshots (run_id, date, snapshot_json)"
                 " VALUES (?, ?, ?)",
                 (run_id, date, json.dumps(snapshot, ensure_ascii=False, default=str)))
