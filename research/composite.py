"""多因子合成 — 滚动 IC / ICIR 因果加权（shift(max(1, horizon))）。"""

import numpy as np
import pandas as pd

from research.factor_eval import calc_ic, calc_layered_returns, summarize_ic

_DATE = "trade_date"


def _xsec_zscore(s: pd.Series) -> pd.Series:
    g = s.groupby(level=_DATE, sort=False)
    std = g.transform("std")
    return (s - g.transform("mean")) / std.where(std != 0)


def combine_factors(factor_df: pd.DataFrame, forward_returns: pd.Series, method: str = "icir",
                    window: int = 60, min_periods: int | None = None,
                    horizon: int = 1) -> pd.Series:
    """多因子合成截面得分（equal / ic / icir，t 日权重仅用截至 t-horizon 的 IC）。"""
    if method not in ("equal", "ic", "icir"):
        raise ValueError(f"未知合成方法: {method!r}，支持 equal/ic/icir")
    if not isinstance(horizon, (int, np.integer)) or horizon < 1:
        raise ValueError(f"horizon 必须为正整数（交易日）: {horizon!r}")
    if factor_df.empty:
        return pd.Series(dtype=float, name="composite")
    z = factor_df.apply(_xsec_zscore)
    if method == "equal":
        return z.mean(axis=1).rename("composite")
    mp = min_periods if min_periods is not None else max(2, window // 2)
    ic_df = pd.DataFrame({c: calc_ic(z[c], forward_returns)[0] for c in z.columns})
    lag = max(1, horizon)
    roll = ic_df.rolling(window, min_periods=mp)
    mean = roll.mean().shift(lag)
    w = mean if method == "ic" else mean / roll.std().shift(lag).where(lambda s: s != 0)
    denom = w.abs().sum(axis=1)
    w = w.div(denom.where(denom != 0), axis=0).fillna(0.0).where(w.notna().any(axis=1), axis=0)
    dates = z.index.get_level_values(_DATE).astype(str)
    w_aligned = w.set_axis(w.index.astype(str)).reindex(dates).to_numpy(dtype=float)
    return pd.Series((z.to_numpy(dtype=float) * w_aligned).sum(axis=1),
                     index=z.index, name="composite")


def evaluate_composite(composite: pd.Series, forward_returns: pd.Series,
                       n_quantiles: int = 10) -> dict:
    """合成因子评估：IC / RankIC 汇总 + 分层累计收益。"""
    ic, ric = calc_ic(composite, forward_returns)
    return {"ic": summarize_ic(ic), "rank_ic": summarize_ic(ric),
            "layered": calc_layered_returns(composite, forward_returns, n_quantiles)}
