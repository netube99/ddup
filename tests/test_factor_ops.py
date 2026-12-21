"""btcore.factors.ops tests: operator math, static analysis, and validation."""

import numpy as np
import pandas as pd
import pytest

from btcore.factors import ops
from tests.test_factor_library import _dates, _idx


@pytest.fixture()
def panel() -> pd.DataFrame:
    syms = tuple("ABCDEF")
    idx = _idx(_dates(30, "2024-01-01"), list(syms))
    close = pd.Series(np.random.default_rng(0).uniform(0.9, 1.1, len(idx)).cumsum() / 30 + 10,
                      index=idx)
    ind = {s: ("I1" if i % 2 == 0 else "I2") for i, s in enumerate(syms)}
    return pd.DataFrame({
        "close_hfq": close, "up_limit": close * 1.1,
        "pct_chg": close.groupby(level="symbol").pct_change(),
        "industry": idx.get_level_values("symbol").map(ind),
    })

@pytest.fixture()
def last_date(panel) -> str:
    return panel.index.get_level_values("trade_date").max()

@pytest.mark.parametrize("expr,fn", [
    ("ma(close_hfq, 5)", lambda c: c.iloc[-5:].mean()),
    ("roc(close_hfq, 5)", lambda c: c.iloc[-1] / c.iloc[-6] - 1),
    ("delay(close_hfq, 3)", lambda c: c.iloc[-4]),
    ("delta(close_hfq, 3)", lambda c: c.iloc[-1] - c.iloc[-4]),
    ("ema(close_hfq, 5)", lambda c: c.ewm(span=5, adjust=False).mean().iloc[-1]),
    ("std(close_hfq, 10)", lambda c: c.iloc[-10:].std()),
    ("sum(close_hfq, 10)", lambda c: c.iloc[-10:].sum()),
    ("max(close_hfq, 10)", lambda c: c.iloc[-10:].max()),
    ("min(close_hfq, 10)", lambda c: c.iloc[-10:].min()),
], ids=["ma", "roc", "delay", "delta", "ema", "std", "sum", "max", "min"])
def test_single_series_ops(panel, last_date, expr, fn):
    assert ops.eval_op_expr(panel, expr)[(last_date, "A")] == pytest.approx(
        fn(panel["close_hfq"].loc[:, "A"])
    )

@pytest.mark.parametrize("op,ref_fn", [
    ("beta", lambda x, y: np.cov(x, y, ddof=0)[0, 1] / np.var(y)),
    ("corr", lambda x, y: np.corrcoef(x, y)[0, 1]),
    ("resid_std", lambda x, y: (
        x - (xm := np.column_stack([np.ones(len(y)), y]))
        @ np.linalg.lstsq(xm, x, rcond=None)[0]
    ).std()),
], ids=["beta", "corr", "resid_std"])
def test_bivariate_ops_match_numpy(panel, last_date, op, ref_fn):
    x = panel["pct_chg"].loc[:, "A"].iloc[-10:].to_numpy()
    y = panel["close_hfq"].loc[:, "A"].iloc[-10:].to_numpy()
    assert ops.eval_op_expr(panel, f"{op}(pct_chg, close_hfq, 10)")[(last_date, "A")] == (
        pytest.approx(ref_fn(x, y))
    )

def test_xsec_ops(panel, last_date):
    c = panel["close_hfq"].loc[last_date]
    assert sorted(ops.eval_op_expr(panel, "rank(close_hfq)").loc[last_date].tolist()) == (
        pytest.approx([i / 6 for i in range(1, 7)])
    )
    assert ops.eval_op_expr(panel, "zscore(close_hfq)").loc[last_date].mean() == pytest.approx(
        0.0, abs=1e-9
    )
    w = ops.eval_op_expr(panel, "winsorize(close_hfq, 0.2)").loc[last_date]
    assert w.max() <= c.quantile(0.8) + 1e-9 and w.min() >= c.quantile(0.2) - 1e-9
    gr = ops.eval_op_expr(panel, "group_rank(close_hfq, industry)").loc[last_date]
    assert sorted(gr.iloc[[0, 2, 4]].tolist()) == pytest.approx([1 / 3, 2 / 3, 1.0])
    m = ops.eval_op_expr(panel, "mean(close_hfq)").loc[last_date]
    assert m.nunique() == 1 and m.iloc[0] == pytest.approx(c.mean())
    gm = ops.eval_op_expr(panel, "group_mean(close_hfq, industry)")
    assert gm.loc[(last_date, "A")] == pytest.approx(c.iloc[[0, 2, 4]].mean())
    vn = ops.eval_op_expr(panel, "neutralize(pct_chg, industry, close_hfq)").loc[last_date]
    sub = panel.loc[last_date]
    xm = np.column_stack([np.ones(6), [0, 1, 0, 1, 0, 1], sub["close_hfq"].to_numpy()])
    ok = sub["pct_chg"].notna().to_numpy()
    y = sub["pct_chg"].to_numpy()[ok]
    assert np.allclose(vn.to_numpy()[ok], y - xm[ok] @ np.linalg.lstsq(xm[ok], y, rcond=None)[0])

def test_composite_ops(panel, last_date):
    ma20 = panel["close_hfq"].groupby(level="symbol").rolling(20).mean()
    above = panel["close_hfq"] >= ma20.droplevel(0).reindex(panel.index)
    v = ops.eval_op_expr(panel, "mean(close_hfq >= ma(close_hfq, 20))")
    assert v.loc[last_date].iloc[0] == pytest.approx(above.loc[last_date].mean())
    for expr in ("close_hfq >= up_limit", "(close_hfq > 10) and (pct_chg > 0)"):
        assert set(ops.eval_op_expr(panel, expr).dropna().unique()) <= {0.0, 1.0}
    assert ops.eval_op_expr(panel, "sum(close_hfq >= up_limit * 0.999, 10)").loc[
        last_date
    ].max() == 0

def test_static_analysis():
    assert ops.has_op_call("roc(close_hfq, 20)") and not ops.has_op_call("dv_ttm / pb")
    assert ops.extract_op_names("mean(close_hfq >= ma(close_hfq, 20))", set()) == (
        {"close_hfq"}, set()
    )
    assert ops.extract_op_names("mom20 - industry_mom", {"mom20", "industry_mom"}) == (
        set(), {"mom20", "industry_mom"}
    )
    for expr, known, exp in (("roc(close_hfq, 20)", {}, 21), ("ma(roc(close_hfq, 20), 10)", {}, 30),
                             ("beta(pct_chg, idx_ret, 250)", {}, 250),
                             ("zscore(mom20)", {"mom20": 21}, 21)):
        assert ops.infer_window(expr, known) == exp
    for expr, exp in (("mean(close_hfq >= ma(close_hfq, 20))", "market"),
                      ("group_mean(mom20, industry)", "group"), ("zscore(mom20)", None)):
        assert ops.collapse_kind(expr) == exp
    for expr, match in (("magic(close, 1)", "未知算子"), ("close.apply(1)", "禁止"),
                        ("ma(close, 0)", "正整数"), ("ma(close)", "参数"),
                        ("1 < close < 2", "链式比较")):
        with pytest.raises(ValueError, match=match):
            ops.validate_op_expr(expr)
    assert ops.OP_NAMES == frozenset(ops._OPS) and {"mean", "group_mean"} <= ops.OP_NAMES
