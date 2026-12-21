"""research.composite 测试：滚动 IC/ICIR 加权合成与评估。"""

import numpy as np
import pandas as pd
import pytest

from research.composite import _xsec_zscore, combine_factors, evaluate_composite

_DATES = pd.date_range("2024-01-01", periods=120).strftime("%Y%m%d")
_SYMS = [f"S{i:02d}" for i in range(30)]


def _mk_data(seed=7, noise=0.05):
    idx = pd.MultiIndex.from_product([_DATES, _SYMS], names=["trade_date", "symbol"])
    rng = np.random.default_rng(seed)
    fwd = pd.Series(rng.normal(0, 1, len(idx)), index=idx)
    return pd.DataFrame({"A": fwd + rng.normal(0, noise, len(idx)),
                         "B": rng.normal(0, 1, len(idx)),
                         "C": -fwd + rng.normal(0, noise, len(idx))}, index=idx), fwd


def test_combine_methods_weights_warmup_and_errors():
    df, fwd = _mk_data()
    exp = df[["A", "B"]].apply(_xsec_zscore).mean(axis=1)
    assert ((combine_factors(df[["A", "B"]], fwd, method="equal") - exp).abs().fillna(0)
            < 1e-12).all()
    comp = combine_factors(df, fwd, method="icir", window=20)
    last = df.loc[comp.dropna().index.get_level_values("trade_date")[-1]].assign(
        comp=comp.loc[comp.dropna().index.get_level_values("trade_date")[-1]])
    assert last["comp"].corr(last["A"]) > 0.9 and last["comp"].corr(last["C"]) < -0.9
    assert abs(last["comp"].corr(last["B"])) < 0.3
    assert combine_factors(df[["A", "C"]], fwd, method="ic", window=20).notna().any()
    w30 = combine_factors(df[["A"]], fwd, method="icir", window=30)
    assert w30.dropna().index.get_level_values("trade_date").min() == _DATES[15]
    assert np.allclose(combine_factors(df[["A"]], fwd, method="ic", window=20),
                       combine_factors(df[["A"]], fwd, method="ic", window=20, horizon=1),
                       equal_nan=True)
    for kw, match in (({"method": "magic"}, "未知合成方法"),
                      ({"method": "ic", "horizon": 0}, "horizon")):
        with pytest.raises(ValueError, match=match):
            combine_factors(df, fwd, **kw)


def test_horizon_shift_and_evaluate():
    df, fwd = _mk_data(noise=0.1)
    ds, i, fwd_p = list(_DATES), 50, fwd.copy()
    fwd_p.loc[(ds[i], _SYMS[0])] += 10.0
    c, cp = (combine_factors(df, f, method="icir", window=20, horizon=5) for f in (fwd, fwd_p))
    lg, lgp = (combine_factors(df, f, method="icir", window=20) for f in (fwd, fwd_p))
    assert np.allclose(c.loc[ds[:i + 5]], cp.loc[ds[:i + 5]], equal_nan=True)
    assert not np.allclose(lg.loc[ds[i + 1:i + 5]], lgp.loc[ds[i + 1:i + 5]], equal_nan=True)
    assert not np.allclose(c.loc[ds[i + 5:]], cp.loc[ds[i + 5:]], equal_nan=True)
    ev = evaluate_composite(combine_factors(df, fwd, method="icir", window=20), fwd)
    assert ev["ic"]["ic_mean"] > 0.5 and ev["layered"]
    assert ev["ic"]["ic_mean"] > abs(evaluate_composite(df["B"], fwd)["ic"]["ic_mean"]) + 0.3
