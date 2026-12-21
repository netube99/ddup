"""Two-path factor supply planning, panel preparation helpers, and materialization."""

import logging
from collections import deque

import numpy as np
import pandas as pd

from btcore.factors import cse, ops
from btcore.factors.expr import extract_expr_names
from btcore.factors.library import eval_spec, spec_names

logger = logging.getLogger(__name__)
REQUIRED_BAR_COLUMNS = ("open", "high", "low", "close", "vol", "adj_factor",
                        "pre_close", "up_limit", "down_limit")
PSEUDO_COLUMNS = frozenset({"idx_ret", "log_mktcap", "industry"})
DEFAULT_WARMUP_DAYS, MAX_CALENDAR_DAYS = 365, 100_000
DERIVED_BASES = {
    **{f"{c}_hfq": frozenset({c, "adj_factor"}) for c in ("open", "high", "low", "close")},
    "pct_chg": frozenset({"close", "pre_close"}),
}

def expand_columns(columns) -> list[str]:
    """Expand derived columns to backend base columns and drop pseudo-columns."""
    out: set[str] = set()
    for c in columns:
        out |= DERIVED_BASES.get(c, set() if c in PSEUDO_COLUMNS else {c})
    return sorted(out)

def validate_required_columns(bars_df: pd.DataFrame) -> None:
    """Fail fast if any contract-required bar column is missing."""
    if missing := [c for c in REQUIRED_BAR_COLUMNS if c not in bars_df.columns]:
        raise ValueError(f"bars 缺必需列: {missing}, 数据契约见 docs/backend_guide.md")

def derive_fields(bars_df: pd.DataFrame) -> None:
    """Compute exact *_hfq and pct_chg columns in place when base columns exist."""
    cols = bars_df.columns
    for src in ("open", "high", "low", "close"):
        if "adj_factor" in cols and src in cols and f"{src}_hfq" not in cols:
            bars_df[f"{src}_hfq"] = bars_df[src] * bars_df["adj_factor"]
    if "pct_chg" not in cols and {"close", "pre_close"} <= set(cols):
        pre = bars_df["pre_close"]
        bars_df["pct_chg"] = (bars_df["close"] - pre) / pre.replace(0, np.nan)

def derive_idx_ret(df: pd.DataFrame, backend, benchmark: str | None) -> pd.Series:
    """Broadcast benchmark daily hfq_close return onto a YYYYMMDD MultiIndex panel."""
    bench_fn = getattr(backend, "get_benchmark_bars", None)
    if not (callable(bench_fn) and benchmark):
        raise ValueError("因子引用 idx_ret 需要 benchmark 且 backend 提供 get_benchmark_bars")
    dates = df.index.get_level_values("trade_date")
    if not dates.empty and (
        not pd.api.types.is_string_dtype(dates)
        or not (isinstance(dates[0], str) and len(dates[0]) == 8 and dates[0].isdigit())
    ):
        raise ValueError(f"idx_ret 派生要求 trade_date 为 %Y%m%d 字符串，收到 {dates[0]!r}")
    bench = bench_fn(benchmark, dates.min(), dates.max())
    if bench is None or bench.empty:
        raise ValueError(f"基准 {benchmark} 无数据, 无法派生 idx_ret")
    ret = bench["hfq_close"].pct_change()
    ret.index = pd.Index(pd.to_datetime(ret.index).strftime("%Y%m%d"))
    return dates.map(ret)

def ensure_pseudo_columns(
    df: pd.DataFrame, needs: dict, panel: str, *, backend, benchmark: str | None = None
) -> None:
    """Attach required pseudo-columns (industry / log_mktcap / idx_ret) in place."""
    if needs.get(f"industry_{panel}"):
        if not callable(fn := getattr(backend, "get_stock_industries", None)):
            raise ValueError("因子引用 industry 分组需要 backend 提供 get_stock_industries")
        syms = df.index.get_level_values("symbol")
        df["industry"] = syms.map(fn(syms.unique().tolist()))
    if needs.get(f"mktcap_{panel}"):
        df["log_mktcap"] = np.log(df["total_mv"].where(df["total_mv"] > 0))
    if needs.get("index"):
        df["idx_ret"] = derive_idx_ret(df, backend, benchmark)

def to_calendar_days(trading_rows: int) -> int:
    """Convert trading-day window to calendar days with bounded Timedelta safety."""
    if trading_rows > MAX_CALENDAR_DAYS or trading_rows * 1.5 + 10 > MAX_CALENDAR_DAYS:
        raise ValueError(f"窗口过大: {trading_rows}")
    return int(trading_rows * 1.5) + 10

def build_factor_plan(nodes: dict[str, dict], entry_names: list[str]) -> dict:
    """Build two-path (main + full-market breadth) materialization plan after CSE."""
    original, nodes = set(nodes), cse.rewrite(nodes)
    cse_temp = sorted(set(nodes) - original)
    nodes = {n: nodes[n] for n in _ref_closure(nodes, {n for n in entry_names if n in nodes})}
    names, order, windows = set(nodes), _topo_order(nodes), infer_windows(nodes)
    collapse = {
        n: kind for n in order
        if ops.has_op_call(nodes[n]["expr"]) and (kind := ops.collapse_kind(nodes[n]["expr"]))
    }
    breadth, main_set = _ref_closure(nodes, set(collapse)), names - set(collapse)
    main_raw = {c for n in main_set for c in spec_names(nodes[n], names)[0]}
    breadth_raw = {c for n in breadth for c in spec_names(nodes[n], names)[0]}
    needs = {
        "market": bool(collapse),
        "index": "idx_ret" in main_raw or "idx_ret" in breadth_raw,
        "industry_main": "industry" in main_raw or "group" in collapse.values(),
        "industry_breadth": "industry" in breadth_raw,
        "mktcap_main": "log_mktcap" in main_raw,
        "mktcap_breadth": "log_mktcap" in breadth_raw,
    }
    if collapse:
        breadth_raw.add("close")
    for side, raw in (("main", main_raw), ("breadth", breadth_raw)):
        if needs[f"mktcap_{side}"]:
            raw.add("total_mv")
    breadth_days = to_calendar_days(max(windows.values(), default=1))
    return {
        "topo": order, "main": main_set, "breadth": breadth, "collapse": collapse,
        "main_columns": main_raw - PSEUDO_COLUMNS, "breadth_columns": breadth_raw - PSEUDO_COLUMNS,
        "needs": needs, "windows": windows, "nodes": nodes, "cse_temp": cse_temp,
        "main_days": max(DEFAULT_WARMUP_DAYS, breadth_days), "breadth_days": breadth_days,
    }

def infer_windows(nodes: dict[str, dict]) -> dict[str, int]:
    """Infer required trading-day history rows for every node in topological order."""
    names, windows = set(nodes), {}
    def _win(text: str) -> int:
        if ops.has_op_call(text):
            return ops.infer_window(text, windows)
        return max((windows.get(r, 1) for r in extract_expr_names(text) & names), default=1)
    for name in _topo_order(nodes):
        w = _win(nodes[name]["expr"])
        windows[name] = max(w, _win(where)) if (where := nodes[name].get("where")) else w
    return windows

def materialize(main_df: pd.DataFrame, breadth_df: pd.DataFrame | None, plan: dict) -> None:
    """Execute two-phase materialization in place and drop temporary CSE columns."""
    nodes = plan["nodes"]
    for df, subset in ((breadth_df, plan["breadth"]), (main_df, plan["main"])):
        if df is None:
            continue
        for name in plan["topo"]:
            if name in subset:
                df[name] = eval_spec(df, nodes[name])
        if df is breadth_df:
            for name, kind in plan["collapse"].items():
                _project(main_df, breadth_df, name, kind)
    for df in (main_df, breadth_df) if (temps := list(plan.get("cse_temp", ()))) else ():
        if df is not None:
            df.drop(columns=temps, inplace=True, errors="ignore")

def validate_materialization(main_df: pd.DataFrame, plan: dict) -> list[dict]:
    """Validate materialized factor columns, separating warmup, gaps, and where masks."""
    issues: list[dict] = []
    def _warn(msg: str) -> None:
        logger.warning(msg)
        issues.append({"level": "warning", "message": msg})
    for name in plan.get("collapse", {}):
        if (col := main_df.get(name)) is None:
            _warn(f"坍缩因子 {name!r} 未物化为主面板列")
            continue
        _, lead_d, lead_r, gap_d, gap_r, _, part_d, part_r = _nan_day_stats(col)
        if lead_d:
            logger.info(f"坍缩因子 {name!r} {lead_d} 日无值（预热区, {lead_r} 行）")
        if gap_d:
            pct = gap_r / len(col) if len(col) else 0.0
            msg = f"坍缩因子 {name!r} {gap_d} 日无值（{gap_r}/{len(col)} 行 NaN, {pct:.1%}）"
            _warn(msg) if pct > 0.05 else logger.info(msg)
        if part_r:
            logger.info(f"坍缩因子 {name!r} 掩码缺失 {part_r} 行（{part_d} 日部分有值）")
    for name in sorted(plan.get("main", ())):
        if (col := main_df.get(name)) is not None and col.isna().all():
            _warn(f"因子列 {name!r} 全窗口无值（{len(col)} 行全 NaN）")
    return issues

def _nan_day_stats(col: pd.Series) -> tuple[int, int, int, int, int, list, int, int]:
    mask = col.isna()
    if not (rows := int(mask.sum())):
        return 0, 0, 0, 0, 0, [], 0, 0
    by_day = mask.groupby(col.index.get_level_values("trade_date")).agg(["sum", "size"])
    all_nan = by_day["sum"] == by_day["size"]
    partial = (by_day["sum"] > 0) & ~all_nan
    valid = by_day.index[~all_nan]
    lead = all_nan & (by_day.index < valid[0]) if len(valid) else (all_nan & False)
    gap = all_nan & (by_day.index > valid[0]) if len(valid) else all_nan
    return (
        rows, int(lead.sum()), int(by_day.loc[lead, "sum"].sum()),
        int(gap.sum()), int(by_day.loc[gap, "sum"].sum()), list(by_day.index[gap]),
        int(partial.sum()), int(by_day.loc[partial, "sum"].sum()),
    )

def _ref_closure(nodes: dict[str, dict], seeds: set[str]) -> set[str]:
    names, closure, stack = set(nodes), set(), list(seeds)
    while stack:
        if (name := stack.pop()) not in closure:
            closure.add(name)
            stack.extend(spec_names(nodes[name], names)[1])
    return closure

def _topo_order(nodes: dict[str, dict]) -> list[str]:
    names, indegree = set(nodes), dict.fromkeys(nodes, 0)
    rdeps: dict[str, set[str]] = {n: set() for n in names}
    for name in names:
        for ref in spec_names(nodes[name], names)[1]:
            indegree[name] += 1
            rdeps[ref].add(name)
    queue, order = deque(sorted(n for n in names if not indegree[n])), []
    while queue:
        order.append(name := queue.popleft())
        for dep in sorted(rdeps[name]):
            indegree[dep] -= 1
            if not indegree[dep]:
                queue.append(dep)
    if len(order) != len(names):
        raise ValueError(f"因子引用存在环: {sorted(names - set(order))}")
    return order

def _project(
    main_df: pd.DataFrame, breadth_df: pd.DataFrame,
    name: str, kind: str, group_col: str = "industry",
) -> None:
    """Project a collapse node onto main_df by (trade_date, symbol), preserving NaN masks."""
    if kind != "market" and group_col not in breadth_df.columns:
        raise ValueError(f"坍缩因子 {name!r} 分组投影需要组键列 {group_col!r}，但广度面板无此列")
    main_df[name] = breadth_df[name].reindex(main_df.index).to_numpy()
    rows, lead_d, _, gap_d, _, gap_dates, _, part_r = _nan_day_stats(main_df[name])
    if gap_d:
        logger.warning("坍缩因子 %r 在 %d 个交易日无值: %s ...", name, gap_d, gap_dates[:5])
    elif rows:
        logger.debug("坍缩因子 %r NaN 属预热/掩码（预热 %d 日, 掩码 %d 行）", name, lead_d, part_r)
