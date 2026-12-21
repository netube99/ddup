"""btcore.factors.library tests: loading, DAG, compute, breadth, and regressions."""

import numpy as np
import pandas as pd
import pytest

from btcore.factors import ops
from btcore.factors import plan as factor_plan
from btcore.factors.expr import evaluate_expr
from btcore.factors.library import (
    _RESERVED_NAMES,
    compute_breadth,
    compute_factors,
    load_library,
    resolve_closure,
    resolve_spec,
)
from research.factor_eval import calc_ic
from tests.conftest import MockDataBackend


def _write_lib(tmp_path, body: str) -> str:
    p = tmp_path / "lib.yaml"
    p.write_text(body, encoding="utf-8")
    return str(p)

def _lib1(tmp_path, name: str, expr: str):
    return load_library(_write_lib(tmp_path, f'factors:\n  {name}:\n    expr: "{expr}"\n'))

def _dates(n: int, start: str = "2024-01-02") -> list[str]:
    return pd.date_range(start, periods=n).strftime("%Y%m%d").tolist()

def _idx(dates, syms):
    return pd.MultiIndex.from_product([dates, list(syms)], names=["trade_date", "symbol"])

def _panel(rows: int = 30) -> pd.DataFrame:
    return pd.DataFrame({"close_hfq": [10 + i * 0.1 + j for i in range(rows) for j in range(3)]},
                        index=_idx(_dates(rows, "2024-01-01"), "ABC"))

class _MiniBackend:
    def __init__(self, dates, bars, industries=None):
        self._dates, self._bars, self._ind = dates, bars, industries
    def get_calendar(self, start, end): return [d for d in self._dates if start <= d <= end]
    def get_stock_industries(self, ts_codes): return {c: self._ind[c] for c in ts_codes}
    def query_bars(self, symbols, start, end, columns=None):
        d = self._bars.index.get_level_values("trade_date")
        df = self._bars[(d >= start) & (d <= end)]
        if symbols is not None:
            df = df[df.index.get_level_values("symbol").isin(symbols)]
        df = df.copy()
        return df.loc[:, sorted(set(columns))] if columns is not None else df

def test_all_nan_object_columns_do_not_crash(tmp_path):
    df = pd.DataFrame({"fd_amount": pd.Series([np.nan] * 4, dtype=object), "close": [1., 2., 3., 4.]
                       }, index=_idx(["20240102", "20240103"], "AB"))
    assert evaluate_expr(df, "fd_amount / (close + 1)").isna().all()
    assert compute_factors(["p"], df, _lib1(tmp_path, "p", "zscore(fd_amount)"))["p"].isna().all()

def test_load_default_and_reserved():
    lib = load_library()
    assert lib["mom20"]["expr"] == "roc(close_hfq, 20)" and lib["value"]["where"] == "pb > 0"
    assert ops.OP_NAMES <= _RESERVED_NAMES and not (set(lib) & ops.OP_NAMES)

@pytest.mark.parametrize("body,match", [
    ("something_else: {}\n", "factors"), ("factors:\n  bad:\n    description: x\n", "缺少 expr"),
    ('factors:\n  bad:\n    expr: "close +"\n', "表达式非法"),
    ('factors:\n  bad:\n    expr: "close.apply(1)"\n', "表达式非法"),
    ('factors:\n  bad:\n    expr: "magic(close, 3)"\n', "未知算子"),
    ('factors:\n  close:\n    expr: "open"\n', "保留列名"),
    ('factors:\n  std:\n    expr: "close_hfq"\n', "保留列名"),
    ("factors:\n  bad:\n    expr: 5\n", "表达式非法"),
    ('factors:\n  bad:\n    expr: "close"\n    where: 5\n', "表达式非法"),
    ('factors:\n  a:\n    expr: "b + 1"\n  b:\n    expr: "a + 1"\n', "环"),
    ('factors:\n  dup:\n    expr: "close"\n  dup:\n    expr: "open"\n', "重复键"),
], ids=["no_factors", "no_expr", "syntax", "method", "unknown_op", "res_col", "res_op",
        "non_str_expr", "non_str_where", "cycle", "dup_key"])
def test_invalid_library_rejected(tmp_path, body, match):
    with pytest.raises(ValueError, match=match):
        load_library(_write_lib(tmp_path, body))

def test_compute_factors_basics():
    xs = pd.DataFrame({"dv_ttm": [2.0, 3.0, 1.0], "pb": [1.0, 2.0, -1.0]}, index=list("ABC"))
    v = compute_factors(["value"], xs)["value"]
    assert v["A"] == pytest.approx(2.0) and v["B"] == pytest.approx(1.5) and pd.isna(v["C"])
    lib, df = load_library(), _panel()
    d, c = df.index.get_level_values("trade_date").max(), df["close_hfq"].loc[:, "A"]
    mom = compute_factors(["mom20"], df, lib)["mom20"].loc[d]
    assert mom["A"] == pytest.approx(c.iloc[-1] / c.iloc[-21] - 1)
    assert compute_factors(["mom_z"], df, lib)["mom_z"][(d, "A")] == pytest.approx(
        (mom["A"] - mom.mean()) / mom.std()
    )
    batch = compute_factors(["mom20", "low_turnover"], df.assign(turnover_rate=5.0))
    assert list(batch.columns) == ["mom20", "low_turnover"]
    with pytest.raises(ValueError, match="可用"):
        compute_factors(["nope"], pd.DataFrame({"close": [1.0]}, index=["A"]))
    bars = MockDataBackend().query_bars(None, "20240603", "20240614")
    vals = compute_factors(["mom3"], bars, {"mom3": {"expr": "roc(close_hfq, 3)"}})["mom3"]
    ic, _ = calc_ic(vals, bars["pct_chg"].groupby(level="symbol").shift(-1), date_col="trade_date")
    assert vals.index.names == ["trade_date", "symbol"] and len(ic) > 0

def test_where_nan_unified_semantics():
    df = pd.DataFrame({"close": [10., 11., 12., 13.] * 2, "w": [np.nan, 1., 1., 1.] * 2},
                      index=_idx(["20240603", "20240604", "20240605", "20240606"], "AB"))
    lf = {"f": {"expr": "roc(close, 1)", "where": "delay(close, 2)"}}
    f = compute_factors(["f"], df, lf)["f"]
    g = compute_factors(["g"], df, {"g": {"expr": "close / 10", "where": "w"}})["g"]
    assert f.loc[("20240603", "A"):("20240604", "B")].isna().all()
    assert f.loc[("20240605", "A")] == pytest.approx(10.0 / 12.0 - 1.0)
    assert f.loc[("20240606", "A")] == pytest.approx(12.0 / 10.0 - 1.0)
    assert pd.isna(g.loc[("20240603", "A")]) and g.loc[("20240603", "B")] == pytest.approx(1.1)
    assert g.loc[("20240604", "A")] == pytest.approx(1.2)

def test_resolve_spec_and_closure():
    assert resolve_spec({"factor": "mom20", "weight": 2.0, "ascending": True}) == {
        "name": "mom20", "weight": 2.0, "ascending": True, "materialize_only": False,
    }
    cl = resolve_closure(["mom_z"])
    assert set(cl) == {"mom_z", "mom20"} and cl["mom20"]["expr"] == "roc(close_hfq, 20)"
    with pytest.raises(ValueError, match="未知因子"):
        resolve_closure(["nope"])

@pytest.mark.parametrize("spec,match", [
    ({"name": "x", "expr": "close"}, "library.yaml"), ({"factor": "nope"}, "未知因子"),
    ({"factor": "mom20", "weight": float("inf")}, "有限数值"),
    ({"factor": "mom20", "weight": float("-inf")}, "有限数值"),
    ({"factor": "mom20", "weight": float("nan")}, "有限数值"),
])
def test_resolve_spec_errors(spec, match):
    with pytest.raises(ValueError, match=match):
        resolve_spec(spec)

def test_breadth_errors_and_empty(tmp_path):
    be = MockDataBackend()
    with pytest.raises(ValueError, match="仅支持坍缩因子"):
        compute_breadth("mom", be, _lib1(tmp_path, "mom", "roc(close, 3)"), "20240603", "20240607")
    class EmptyCal(MockDataBackend):
        def get_calendar(self, start, end): return []
    r = compute_breadth("p", EmptyCal(), _lib1(tmp_path, "p", "mean(close >= ma(close, 3))"),
                        "20240603", "20240614")
    assert isinstance(r, pd.Series) and len(r) == 0
    lib_i = _lib1(tmp_path, "i", "mean(idx_ret + close)")
    with pytest.raises(ValueError, match="benchmark"):
        compute_breadth("i", be, lib_i, "20240603", "20240614")
    assert compute_breadth("i", be, lib_i, "20240603", "20240614", benchmark="000300.SH").dropna(
    ).shape[0] > 0
    m = compute_breadth("m", be, _lib1(tmp_path, "m", "mean(log_mktcap + close)"),
                        "20240603", "20240614")
    assert len(m) > 0 and m.notna().all()

def test_breadth_matches_full_and_warmup(tmp_path):
    lib, be = _lib1(tmp_path, "pct_above", "mean(close >= ma(close, 3))"), MockDataBackend()
    full = compute_factors(["pct_above"], be.query_bars(None, "20240603", "20240614"), lib)
    full = full.groupby(level="trade_date")["pct_above"].first()
    stream = compute_breadth("pct_above", be, lib, "20240603", "20240614", chunk_days=10)
    c = full.index.intersection(stream.index)
    assert len(c) > 0
    pd.testing.assert_series_equal(full[c].astype(float), stream[c].astype(float),
                                   check_names=False, rtol=1e-9)
    dl = load_library()
    cal = be.get_calendar("20240601", "20240628")
    pd.testing.assert_series_equal(
        compute_breadth("adv_dec_ratio", be, dl, "20240601", "20240628"),
        compute_breadth("adv_dec_ratio", be, dl, cal[0], "20240628"), check_names=False,
    )
    cal2 = be.get_calendar("20240603", "20240628")
    f2 = compute_breadth("adv_dec_ratio", be, dl, cal2[0], cal2[10])
    l2 = compute_breadth("adv_dec_ratio", be, dl, cal2[3], cal2[10])
    assert f2.loc[cal2[3]] == pytest.approx(l2.loc[cal2[3]]) and f2.loc[cal2[3]] != 0.0

def test_breadth_chunk_days_invariance_with_suspension(tmp_path):
    dates = pd.bdate_range("2024-01-02", periods=60).strftime("%Y%m%d").tolist()
    gap = set(dates[10:40])
    rows = [(d, s, b + sl * i) for i, d in enumerate(dates)
            for s, b, sl in (("A", 10.0, 0.3), ("B", 40.0, 0.3), ("C", 30.0, 0.0))
            if not (s == "B" and d in gap)]
    bars = pd.DataFrame({"close": [r[2] for r in rows], "adj_factor": 1.0},
                        index=pd.MultiIndex.from_tuples([(r[0], r[1]) for r in rows],
                                                        names=["trade_date", "symbol"]))
    be = _MiniBackend(dates, bars)
    lib = _lib1(tmp_path, "d", "mean(close_hfq / ma(close_hfq, 5) - 1)")
    out = {c: compute_breadth("d", be, lib, dates[0], dates[-1], chunk_days=c)
           for c in (1, 17, 60, 1000)}
    ref = out[1000]
    assert list(ref.index) == dates and ref.iloc[4:].notna().all() and ref.iloc[40:].notna().all()
    for c in (1, 17, 60):
        pd.testing.assert_series_equal(out[c].astype(float), ref.astype(float),
                                       check_names=False, rtol=1e-12, atol=0)

def test_breadth_group_mean_and_industry(tmp_path):
    dates = _dates(5, "2024-06-03")
    bars = pd.DataFrame({"close": [10., 30., 20., 40.] * 5}, index=_idx(dates, "ABCD"))
    be = _MiniBackend(dates, bars, {"A": "IND1", "B": "IND1", "C": "IND2", "D": "IND2"})
    res = compute_breadth("g", be, _lib1(tmp_path, "g", "group_mean(close, industry)"),
                          dates[0], dates[-1])
    assert list(res.index) == dates and (res == 25.0).all()
    class IndBe(MockDataBackend):
        def get_stock_industries(self, ts_codes): return {c: f"IND_{c[:3]}" for c in ts_codes}
    ibe, lib = IndBe(), _lib1(tmp_path, "im", "group_mean(roc(close_hfq, 1), industry)")
    r2 = compute_breadth("im", ibe, lib, "20240603", "20240628", chunk_days=10)
    b2 = ibe.query_bars(None, "20240603", "20240628", columns=["close", "adj_factor"]).sort_index()
    factor_plan.derive_fields(b2)
    factor_plan.ensure_pseudo_columns(b2, {"industry_main": True}, "main", backend=ibe)
    g = compute_factors(["im"], b2, lib)["im"].to_frame().assign(industry=b2["industry"].to_numpy())
    gm = g.groupby([g.index.get_level_values("trade_date"), "industry"])["im"].first().groupby(
        level="trade_date"
    ).mean()
    c = gm.index.intersection(r2.index)
    pd.testing.assert_series_equal(gm[c].astype(float), r2[c].astype(float),
                                   check_names=False, rtol=1e-6)

def test_bool_sum_is_arithmetic_score():
    df = pd.DataFrame({
        "ema_5": [1, 3, 4] * 2, "ema_20": [2, 2, 3] * 2, "ema_60": [3, 4, 2] * 2,
        "ema_250": [4, 1, 1] * 2, "macd_dif": [1, 1, 3] * 2, "macd_dea": [2] * 6,
        "close": [5, 5, 3] * 2, "close_hfq": [5, 5, 3] * 2, "bbi": [3] * 6,
        "dmi_pdi": [6] * 6, "dmi_mdi": [1] * 6,
    }, index=_idx(["20240102", "20240103"], "ABC"))
    ema = ((df["ema_5"] > df["ema_20"]).astype(int) + (df["ema_20"] > df["ema_60"]).astype(int)
           + (df["ema_60"] > df["ema_250"]).astype(int))
    got_e = compute_factors(["ema_bullish"], df)["ema_bullish"]
    pd.testing.assert_series_equal(got_e, ema.astype(float).rename(got_e.name), check_dtype=False)
    bear = ((df["macd_dif"] <= df["macd_dea"]).astype(int) + (df["close_hfq"] < df["bbi"]).astype(
        int) + (ema < 3).astype(int) + (df["dmi_pdi"] < df["dmi_mdi"]).astype(int))
    got_b = compute_factors(["bear_signal_count"], df)["bear_signal_count"]
    pd.testing.assert_series_equal(got_b, bear.astype(float).rename(got_b.name), check_dtype=False)
    assert got_e.max() == 3.0 and got_b.max() >= 2.0

def test_backlog_definition_fixes():
    lib, d12 = load_library(), _dates(12)
    a = [20., 19.8, 19.6, 19.4, 19.2, 19., 18.8, 18.6, 18.4, 18.2, 19., 19.6]
    b = [10., 10.2, 10.4, 10.6, 10.8, 11., 11.2, 11.4]
    mi = pd.MultiIndex.from_tuples([(d, "A") for d in d12] + [(d, "B") for d in d12[4:]],
                                   names=["trade_date", "symbol"])
    md = compute_factors(["mom_diverge"], pd.DataFrame({"close_hfq": a + b}, index=mi), lib)[
        "mom_diverge"
    ]
    assert md.xs("B", level="symbol").isna().all() and md.loc[(d12[-1], "A")] == 1.0
    assert a[-1] / a[-4] - 1 > 0 and a[-1] / a[1] - 1 < 0
    vr = pd.DataFrame({"volume_ratio": [1., 1.1, 0., 1.2, 1.3, 1.5, 1.1, 1., 1.2, 1.4, 1.6, 1.8],
                       "turnover_rate": [2., 2., 0.] + [2.] * 9}, index=_idx(d12, "A"))
    vo = compute_factors(["volume_impulse", "turnover_chg"], vr, lib)
    for col, cases in {"volume_impulse": {7: None, 9: 1.4 / 1.3 - 1, 10: 1.6 / 1.5 - 1},
                       "turnover_chg": {7: None, 9: 0.0, 10: 0.0}}.items():
        s = vo[col]
        assert not np.isinf(s.to_numpy()).any() and np.isnan(s.iloc[:5]).all()
        for i, w in cases.items():
            assert pd.isna(s.iloc[i]) if w is None else s.iloc[i] == pytest.approx(w)
    rep = compute_factors(["rep_intensity"], pd.DataFrame(
        {"rep_amount": [25_652_800., 0., 1e8], "circ_mv": [4e5, 5e5, 1e6]},
        index=_idx(["20240605"], "ABC")), lib)["rep_intensity"]
    assert rep.iloc[0] == pytest.approx(25_652_800 / 4e9) and pd.isna(rep.iloc[1])
    assert rep.iloc[2] == pytest.approx(0.01)
    dl = compute_factors(["dist_to_limit"], pd.DataFrame(
        {"close": [10., 33.85, 5.], "up_limit": [11., 99999.999, 999999.999]},
        index=_idx(["20241103"], "ABC")), lib)["dist_to_limit"]
    assert dl.iloc[0] == pytest.approx(0.1) and dl.iloc[1:].isna().all()
    d30, ret, rv = _dates(30), [0.01] * 25 + [-0.05] * 5, np.linspace(9.5, 10.5, 30)
    co = compute_factors(["cvw_mkt_gate", "cvw_ma5"], pd.DataFrame(
        {"close": np.repeat(rv, 2), "avg_price": np.repeat(rv * 0.999, 2),
         "idx_ret": np.repeat(ret, 2)}, index=_idx(d30, "AB")), lib)
    raw = pd.Series(ret)
    off = {d30[i] for i in range(19, 30) if raw.iloc[i - 19:i + 1].sum() <= 0}
    for d in d30:
        c = co["cvw_mkt_gate"].xs(d, level="trade_date")
        if d in off or d in d30[:19]:
            assert c.isna().all(), d
        else:
            pd.testing.assert_series_equal(c, co["cvw_ma5"].xs(d, level="trade_date"),
                                           check_names=False)
    eo = compute_factors(["elg_lg_div", "elg_net_rate", "lg_net_rate"], pd.DataFrame(
        {"buy_elg_amount": [24799.25], "sell_elg_amount": [40527.94], "buy_lg_amount": [30842.4],
         "sell_lg_amount": [30859.68], "amount": [1_114_156.]}, index=_idx(["20240605"], "A")), lib)
    got = eo["elg_lg_div"].iloc[0]
    assert got == pytest.approx(((24799.25 - 40527.94) - (30842.4 - 30859.68)) / 1_114_156. * 10)
    assert got == pytest.approx(-0.1410, abs=1e-4)
    assert got == pytest.approx(eo["elg_net_rate"].iloc[0] - eo["lg_net_rate"].iloc[0])
    n = 26
    cl = np.array([10 + 0.3 * i + j for i in range(n) for j in range(3)]) * np.array(
        [1., 0.97, 1.05] * n
    )
    af = pd.DataFrame({"close_hfq": cl, "idx_ret": 0.008}, index=_idx(_dates(n), "ABC"))
    ao = compute_factors(["alpha_z5", "alpha_z20", "mom_z"], af, lib)
    cdf = af["close_hfq"].unstack("symbol")
    for w, col in ((5, "alpha_z5"), (20, "alpha_z20")):
        mom = cdf / cdf.shift(w) - 1
        z = mom.sub(mom.mean(axis=1), axis=0).div(mom.std(axis=1, ddof=1), axis=0)
        pd.testing.assert_frame_equal(ao[col].unstack("symbol"), z,
                                      check_names=False, check_freq=False)
    pd.testing.assert_series_equal(ao["alpha_z20"].sort_index(), ao["mom_z"].sort_index(),
                                   check_names=False)
