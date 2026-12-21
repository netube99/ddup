"""Training panel construction reusing the exact btcore.factors.plan pipeline."""
import logging

import numpy as np
import pandas as pd

from btcore.factors import plan as factor_plan
from btcore.factors.library import resolve_closure
from btcore.ml.spec import ModelSpec

logger = logging.getLogger(__name__)
_FACTOR_ISSUE_LEVELS = {"warning": logger.warning, "error": logger.error}


def build_panel(
    backend, symbols: list[str] | None, start: str, end: str,
    spec: ModelSpec, library: dict, benchmark: str | None = None,
) -> pd.DataFrame:
    """Build materialized feature panel for [start, end] with automatic warmup."""
    factors = list(spec.features)
    if not factors and not spec.raw_features:
        raise ValueError(f"模型 {spec.name} 无面板特征")
    fplan = (
        factor_plan.build_factor_plan(resolve_closure(factors, library), factors)
        if factors else None
    )
    cols = set(factor_plan.REQUIRED_BAR_COLUMNS) | set(spec.raw_features)
    if fplan:
        cols |= fplan["main_columns"]
    warmup = fplan["main_days"] if fplan else factor_plan.DEFAULT_WARMUP_DAYS
    start_ts = pd.Timestamp(start)

    def _load(syms, days, raw_cols, panel_tag=None):
        s = (start_ts - pd.Timedelta(days=days)).strftime("%Y%m%d")
        req = factor_plan.expand_columns(raw_cols)
        if panel_tag is None:
            logger.info("训练面板加载: %s ~ %s, %d 列, warmup=%dd", s, end, len(req), days)
        df = backend.query_bars(syms, s, end, columns=req)
        if panel_tag is None and (df is None or len(df) == 0):
            raise RuntimeError("backend.query_bars 返回空数据")
        df.sort_index(inplace=True)
        if panel_tag is None:
            factor_plan.validate_required_columns(df)
        factor_plan.derive_fields(df)
        return df

    bars_df = _load(symbols, warmup, cols)
    if fplan:
        bdf = _load(None, fplan["breadth_days"], fplan["breadth_columns"], "breadth") if (
            fplan["needs"]["market"]
        ) else None
        if bdf is not None:
            factor_plan.ensure_pseudo_columns(
                bdf, fplan["needs"], "breadth", backend=backend, benchmark=benchmark
            )
        factor_plan.ensure_pseudo_columns(
            bars_df, fplan["needs"], "main", backend=backend, benchmark=benchmark
        )
        factor_plan.materialize(bars_df, bdf, fplan)
        for issue in factor_plan.validate_materialization(bars_df, fplan):
            log_fn = _FACTOR_ISSUE_LEVELS.get(issue["level"])
            if log_fn is None:
                logger.warning("[因子验证] 未知 issue level %r, 按 warning 处理", issue["level"])
                log_fn = logger.warning
            log_fn("[因子验证] %s", issue["message"])

    dts = bars_df.index.get_level_values("trade_date")
    res = bars_df.loc[(dts >= start) & (dts <= end)].replace([np.inf, -np.inf], np.nan)
    logger.info(
        "训练面板: %d 行, %d 只, %s ~ %s",
        len(res), res.index.get_level_values("symbol").nunique(), start, end,
    )
    return res


def apply_pit_membership(panel: pd.DataFrame, members_by_date: dict | None) -> pd.DataFrame:
    """Filter panel to point-in-time index constituents matching engine universe."""
    if not members_by_date:
        return panel
    members = {str(d): set(v) for d, v in members_by_date.items()}
    snaps = np.array(sorted(members), dtype=object)
    idx = snaps.searchsorted(
        panel.index.get_level_values("trade_date").to_numpy(dtype=object), side="right"
    ) - 1
    syms, mask = panel.index.get_level_values("symbol"), np.zeros(len(panel), dtype=bool)
    for k, d in enumerate(snaps):
        if (rows := np.flatnonzero(idx == k)).size:
            mask[rows] = syms.take(rows).isin(members[d])
    if (panel := panel[mask]).empty:
        raise RuntimeError("PIT 训练域过滤后为空——index_universe 快照与训练窗口无交集")
    return panel
