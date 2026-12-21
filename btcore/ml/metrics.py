"""Self-contained ML evaluation metrics matching research/factor_eval."""
import numpy as np
import pandas as pd


def daily_rank_ic(pred: pd.Series, label: pd.Series) -> pd.Series:
    """Daily cross-sectional Spearman IC for (trade_date, symbol) series."""
    df = pd.DataFrame({"p": pred, "y": label}).dropna()
    if df.empty:
        return pd.Series(dtype=float)
    fn = lambda g: np.nan if len(g) < 5 else g["p"].rank().corr(g["y"].rank())  # noqa: E731
    return df.groupby(level="trade_date", sort=False).apply(fn).dropna()


def summarize_ic(ic: pd.Series) -> dict:
    """Summarize IC series into mean, std, ICIR, positive ratio, and day count."""
    ic = ic.dropna()
    if ic.empty:
        return {"ic_mean": 0.0, "ic_std": 0.0, "icir": 0.0, "ic_pos_ratio": 0.0, "n_days": 0}
    mean, std = float(ic.mean()), float(ic.std())
    return {"ic_mean": mean, "ic_std": std, "icir": mean / std if std > 1e-12 else 0.0,
            "ic_pos_ratio": float((ic > 0).mean()), "n_days": int(len(ic))}


def layered_returns(pred: pd.Series, fwd_ret: pd.Series, n_layers: int = 10) -> dict:
    """Daily quantile-layered mean forward returns, long-short spread, monotonicity."""
    empty = {"layer_mean": {}, "long_short": 0.0, "monotonic": False}
    df = pd.DataFrame({"p": pred, "r": fwd_ret}).dropna()
    if df.empty:
        return empty
    layer = lambda g: (  # noqa: E731
        pd.Series(np.nan, index=g.index) if len(g) < n_layers * 2
        else pd.qcut(g, n_layers, labels=False, duplicates="drop").astype(float)
    )
    df["layer"] = df.groupby(level="trade_date", sort=False)["p"].transform(layer)
    lm = df.dropna(subset=["layer"]).groupby("layer")["r"].mean()
    if len(lm) < 2:
        return empty
    return {"layer_mean": {int(k): float(v) for k, v in lm.items()},
            "long_short": float(lm.iloc[-1] - lm.iloc[0]),
            "monotonic": bool(lm.is_monotonic_increasing)}
