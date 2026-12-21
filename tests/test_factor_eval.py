"""因子评估工具单元测试 — 纯函数。"""

import numpy as np
import pandas as pd
import pytest

from research.factor_eval import (
    _fmt_number,
    calc_factor_corr,
    calc_ic,
    calc_ic_decay,
    calc_layered_returns,
    summarize_ic,
)


def _s(data: dict[tuple[str, str], float]) -> pd.Series:
    return pd.Series(list(data.values()),
                     index=pd.MultiIndex.from_tuples(data.keys(), names=["trade_date", "symbol"]))


def _panel(n_sym=20, seed=7):
    rng = np.random.default_rng(seed)
    days = [f"202401{d:02d}" for d in range(1, 11)]
    idx = pd.MultiIndex.from_product([days, [f"S{i}" for i in range(n_sym)]],
                                     names=["trade_date", "symbol"])
    a = rng.normal(size=len(idx))
    return pd.DataFrame({"A": a, "B": a * 0.5 + rng.normal(scale=0.5, size=len(idx))},
                        index=idx), days


class TestCalcIC:
    @pytest.mark.parametrize("rets,expected", [
        ([0.01, 0.02, 0.03], 1.0),
        ([0.03, 0.02, 0.01], -1.0),
    ], ids=["pos", "neg"])
    def test_perfect_ic(self, rets, expected):
        fv = _s({("20240101", k): v for k, v in zip("ABC", (1.0, 2.0, 3.0))})
        ic, ric = calc_ic(fv, _s({("20240101", k): v for k, v in zip("ABC", rets)}))
        assert ic.iloc[0] == pytest.approx(expected, abs=0.01)
        if expected > 0:
            assert ric.iloc[0] == pytest.approx(expected, abs=0.01)

    def test_random_multidate_and_small_group(self):
        rng = np.random.default_rng(42)
        ks = [("20240101", f"S{i:03d}") for i in range(50)]
        ic, ric = calc_ic(_s(dict(zip(ks, rng.standard_normal(50)))),
                          _s(dict(zip(ks, rng.standard_normal(50)))))
        assert abs(ic.iloc[0]) < 0.3 and abs(ric.iloc[0]) < 0.3
        fv = _s({("20240101", "A"): 1, ("20240101", "B"): 2, ("20240101", "C"): 3,
                 ("20240102", "A"): 3, ("20240102", "B"): 2, ("20240102", "C"): 1})
        fr = _s({("20240101", "A"): 0.01, ("20240101", "B"): 0.02, ("20240101", "C"): 0.03,
                 ("20240102", "A"): 0.03, ("20240102", "B"): 0.02, ("20240102", "C"): 0.01})
        ic2, _ = calc_ic(fv, fr)
        assert len(ic2) == 2 and all(ic2.iloc[i] == pytest.approx(1.0, abs=0.01) for i in (0, 1))
        assert np.isnan(calc_ic(_s({("20240101", "A"): 1, ("20240101", "B"): 2}),
                                _s({("20240101", "A"): 0.01, ("20240101", "B"): 0.02}))[0].iloc[0])


def test_layered_summarize_and_fmt():
    syms = "ABCDEF"
    res = calc_layered_returns(
        _s({("20240101", k): float(i + 1) for i, k in enumerate(syms)}),
        _s({("20240101", k): r for k, r in zip(syms, (-0.03, -0.02, 0.01, 0.02, 0.03, 0.05))}),
        n_quantiles=3)
    assert 1 in res and 3 in res and res[3].iloc[0] > res[1].iloc[0]
    sp = summarize_ic(pd.Series([0.05, 0.03, 0.07, 0.01, 0.04]))
    assert sp["ic_positive_ratio"] == 1.0 and sp["icir"] > 0 and sp["n_days"] == 5
    sm = summarize_ic(pd.Series([0.05, -0.02, 0.03, -0.01, 0.01]))
    assert sm["ic_positive_ratio"] == 0.6 and sm["n_days"] == 5
    se = summarize_ic(pd.Series(dtype=float))
    assert se["n_days"] == 0 and all(pd.isna(se[k]) for k in (
        "ic_mean", "ic_std", "icir", "ic_positive_ratio"))
    assert _fmt_number(float("nan")) == "—" and _fmt_number(None) == "—"
    assert _fmt_number(0.123456) == "0.1235"


def test_calc_factor_corr_and_decay_validation():
    df, days = _panel()
    d_c, d_n = df.copy(), df.copy()
    d_c.loc[("20240104", slice(None)), "B"] = 0.0
    d_n.loc[("20240104", slice(None)), "B"] = np.nan
    daily = [np.corrcoef(d_c.loc[d, "A"], d_c.loc[d, "B"])[0, 1] for d in days if d != "20240104"]
    assert len(daily) == 9
    assert calc_factor_corr(d_c).loc["A", "B"] == pytest.approx(float(np.mean(daily)))
    assert calc_factor_corr(d_c).loc["A", "B"] == pytest.approx(calc_factor_corr(d_n).loc["A", "B"])
    mat = calc_factor_corr(df.assign(C=1.0))
    assert pd.isna(mat.loc["A", "C"]) and pd.isna(mat.loc["C", "A"])
    assert mat.loc["A", "B"] == pytest.approx(calc_factor_corr(df[["A", "B"]]).loc["A", "B"])
    empty = pd.Series(dtype=float)
    for bad in ([-1, 1], [0]):
        with pytest.raises(ValueError, match="正整数"):
            calc_ic_decay(empty, empty, bad)
