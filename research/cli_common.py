"""CLI 公共样板 — provider 构建、run_id 解析与用户输入错误通道。"""

import importlib
import os
import sys

import duckdb

DEFAULT_BACKEND = "adapters.tushare:TushareBackend"
for _s in (sys.stdout, sys.stderr):
    try:
        if _s is not None and hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def fail(message: str) -> int:
    """打印用户输入错误到 stderr 并返回退出码 1。"""
    print(f"错误：{message}", file=sys.stderr)
    return 1


def validate_date_range(start: str, end: str) -> str | None:
    """校验 YYYYMMDD 起止区间；合法返回 None，否则返回错误消息。"""
    for lbl, val in (("--start", start), ("--end", end)):
        if len(val) != 8 or not val.isdigit():
            return f"{lbl} 日期须为 8 位数字 YYYYMMDD，实际: {val!r}"
    return f"起止日期颠倒：--start {start} > --end {end}" if start > end else None


def _load_backend():
    spec = os.environ.get("DDUP_BACKEND", DEFAULT_BACKEND).strip()
    mod_name, _, cls_name = spec.partition(":")
    if not mod_name or not cls_name:
        raise ValueError(f"DDUP_BACKEND 需为 'module:Class' 格式，实际: {spec!r}")
    try:
        module = importlib.import_module(mod_name)
    except ModuleNotFoundError as exc:
        missing = exc.name or ""
        if missing == mod_name or mod_name.startswith(missing + "."):
            raise ValueError(f"DDUP_BACKEND 指向的模块不存在: {spec}") from exc
        raise
    try:
        return getattr(module, cls_name)()
    except AttributeError as exc:
        raise ValueError(f"DDUP_BACKEND 指向的类不存在: {spec}") from exc


def make_provider():
    """构建 DataProvider（调用方负责 provider.backend.close()）。"""
    from btcore.provider import DataProvider

    return DataProvider(_load_backend())


def latest_run_id(conn: duckdb.DuckDBPyConnection) -> int | None:
    """runs 表最新 run_id；无记录返回 None。"""
    row = conn.execute("SELECT MAX(run_id) FROM runs").fetchone()
    return row[0] if row else None
