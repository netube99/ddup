"""btcore.factors.plan tests: plan derivation, materialization, causality, and engine e2e."""

import logging

import numpy as np
import pandas as pd
import pytest

from btcore.engine import Engine
from btcore.factors import plan
from btcore.factors.library import eval_spec
from btcore.provider import DataProvider
from btcore.strategy_loader import load_strategy
from tests.conftest import MockDataBackend, make_factor_panel
from tests.test_factor_library import _dates, _idx

_NODES = {
    "mom20": {"expr": "roc(close_hfq, 20)"},
    "mom_z": {"expr": "zscore(mom20)"},
    "industry_mom": {"expr": "group_mean(mom20, industry)"},
    "pct_above_ma20": {"expr": "mean(close_hfq >= ma(close_hfq, 20))"},
    "rel_mom": {"expr": "mom20 - industry_mom", "where": "pct_above_ma20 > 0.5"},
}

def _mk(dates, syms, seed=1):
    return make_factor_panel(dates, list(syms), seed=seed, industry=True)

def _ck_mat(dates, b_dates=None):
    m, b = _mk(dates, "ABC"), _mk(dates if b_dates is None else b_dates, "ABCDE", seed=2)
    p = plan.build_factor_plan({"ck": {"expr": "mean(close_hfq > 0)"}}, ["ck"])
    plan.materialize(m, b, p)
    return m, p

def test_build_plan_scopes_flags_and_warmup():
    p = plan.build_factor_plan(_NODES, ["rel_mom", "mom_z"])
    assert p["collapse"] == {"industry_mom": "group", "pct_above_ma20": "market"}
    assert p["breadth"] == {"industry_mom", "pct_above_ma20", "mom20"}
    assert p["main"] == {"mom20", "mom_z", "rel_mom"} and p["main_columns"] == {"close_hfq"}
    assert p["breadth_columns"] == {"close_hfq", "close"} and p["main_days"] == 365
    n = p["needs"]
    assert n["market"] and n["industry_main"] and n["industry_breadth"] and not n["index"]
    pe = plan.build_factor_plan({"pct_sealed": {"expr": "mean(fd_amount > 0)"}}, ["pct_sealed"])
    assert pe["collapse"] == {"pct_sealed": "market"} and "close" in pe["breadth_columns"]
    assert plan.expand_columns(pe["breadth_columns"]) != ["fd_amount"]
    pz = plan.build_factor_plan(_NODES, ["mom_z"])
    assert not pz["needs"]["market"] and not pz["breadth"] and pz["main"] == {"mom_z", "mom20"}
    pf = plan.build_factor_plan({"b": {"expr": "beta(pct_chg, idx_ret, 250)"},
                                 "n": {"expr": "neutralize(mom, industry, log_mktcap)"},
                                 "mom": {"expr": "roc(close_hfq, 20)"}}, ["b", "n"])
    assert pf["needs"]["index"] and pf["needs"]["mktcap_main"] and "total_mv" in pf["main_columns"]
    pb = plan.build_factor_plan({"b": {"expr": "beta(pct_chg, idx_ret, 250)"}}, ["b"])
    assert pb["main_days"] > 365 and pb["breadth_days"] == int(250 * 1.5) + 10

@pytest.mark.parametrize("nodes,targets,expected", [
    ({"f": {"expr": "ma(roc(close_hfq, 20), 10)"}}, ["f"], {"f": 30}),
    (_NODES, ["rel_mom", "mom_z"],
     {"mom20": 21, "mom_z": 21, "industry_mom": 21, "pct_above_ma20": 20, "rel_mom": 21}),
    ({"e": {"expr": "ema(close_hfq, 10)"}}, ["e"], {"e": 30}),
], ids=["nested", "ref_transitive", "ema"])
def test_window_inference(nodes, targets, expected):
    w = plan.build_factor_plan(nodes, targets)["windows"]
    assert all(w[k] == v for k, v in expected.items())

def test_window_bounds():
    assert (plan.to_calendar_days(1), plan.to_calendar_days(66660)) == (11, 100_000)
    for bad in (66661, 10_000_000):
        with pytest.raises(ValueError, match="窗口过大"):
            plan.to_calendar_days(bad)
    for expr in ("ma(close_hfq, 10000000)", "mean(ma(close_hfq, 10000000))"):
        with pytest.raises(ValueError, match="窗口过大"):
            plan.build_factor_plan({"f": {"expr": expr}}, ["f"])

def test_materialize_breadth_group_where_and_causality():
    dates = _dates(40, "2024-01-01")
    p = plan.build_factor_plan(_NODES, ["rel_mom", "mom_z"])
    m1, b1 = _mk(dates, "ABC"), _mk(dates, "ABCDE", seed=2)
    m2, b2 = m1.copy(), b1.copy()
    plan.materialize(m1, b1, p)
    d = dates[-1]
    ma20 = b1["close_hfq"].groupby(level="symbol").rolling(20).mean()
    above = (b1["close_hfq"] >= ma20.droplevel(0).reindex(b1.index)).astype(float)
    assert m1.loc[(d, "A"), "pct_above_ma20"] == pytest.approx(above.loc[d].mean())
    assert m1.loc[d, "pct_above_ma20"].nunique() == 1
    roc20 = b1["close_hfq"] / b1["close_hfq"].groupby(level="symbol").shift(20) - 1
    assert m1.loc[(d, "A"), "industry_mom"] == pytest.approx(roc20.loc[d][["A", "C", "E"]].mean())
    assert m1.loc[(d, "B"), "industry_mom"] == pytest.approx(roc20.loc[d][["B", "D"]].mean())
    pct = m1["pct_above_ma20"]
    assert m1.loc[pct <= 0.5, "rel_mom"].isna().all() and (pct[m1["rel_mom"].notna()] > 0.5).all()
    cut = dates[-6]
    for df in (m2, b2):
        df.loc[df.index.get_level_values("trade_date") > cut, "close_hfq"] *= 100
    plan.materialize(m2, b2, p)
    early = m1.index.get_level_values("trade_date") <= cut
    for col in ("mom20", "industry_mom", "pct_above_ma20", "mom_z", "rel_mom"):
        a, b = m1.loc[early, col], m2.loc[early, col]
        assert (a.isna() == b.isna()).all() and ((a - b).abs().fillna(0) < 1e-9).all(), col
    assert (m1["mom20"][~early] != m2["mom20"][~early]).any()

class _IndBackend(MockDataBackend):
    def get_stock_industries(self, ts_codes: list[str]) -> dict[str, str]:
        return {s: f"IND-{hash(s) % 4}" for s in ts_codes}

def _eng(tmp_path, factor: str, lib_body: str | None = None) -> Engine:
    lib_line = ""
    if lib_body is not None:
        (tmp_path / "lib.yaml").write_text(lib_body, encoding="utf-8")
        lib_line = "factor_library: lib.yaml\n"
    yp = tmp_path / "s.yaml"
    yp.write_text(f"strategy: strategies.examples.rolling_ranker:RollingRanker\n{lib_line}"
                  f"config:\n  top_k: 3\n  max_positions: 3\nfactor_specs:\n  - factor: {factor}\n",
                  encoding="utf-8")
    return Engine(load_strategy(str(yp)), DataProvider(_IndBackend()),
                  initial_capital=1_000_000, db_path=":memory:")

def test_engine_e2e_breadth_beta_and_huge_window(tmp_path):
    e1 = _eng(tmp_path, "pct_above_ma20")
    e1.run("20240603", "20240628")
    day = e1.bars_df.loc[e1.bars_df.index.get_level_values("trade_date").max(), "pct_above_ma20"]
    assert day.nunique() == 1 and 0.0 <= day.iloc[0] <= 1.0
    assert e1.bars_df["pct_above_ma20"].notna().all()
    e2 = _eng(tmp_path, "industry_mom")
    e2.run("20240603", "20240628")
    df2 = e2.bars_df.dropna(subset=["industry_mom"])
    assert df2.groupby([df2.index.get_level_values("trade_date"), "industry"])[
        "industry_mom"
    ].nunique().eq(1).all()
    with pytest.raises(ValueError, match="窗口过大"):
        _eng(tmp_path, "huge", 'factors:\n  huge:\n    expr: "ma(close_hfq, 10000000)"\n').prepare(
            "20240603", "20240628"
        )
    e4 = _eng(tmp_path, "idx_beta",
              'factors:\n  idx_beta:\n    expr: "beta(pct_chg, idx_ret, 5)"\n')
    e4.run("20240603", "20240628")
    last = e4.bars_df.index.get_level_values("trade_date").max()
    assert "idx_ret" in e4.bars_df.columns and e4.bars_df.loc[last, "idx_beta"].notna().any()

def test_collapse_integrity_and_project_warnings(caplog):
    d = _dates(10, "2024-01-01")
    def _cf(bd):
        m, b = _mk(d, "ABC"), _mk(bd, "ABC").assign(tc=42.0)
        return m, b, plan.build_factor_plan({"tc": {"expr": "mean(close_hfq)"}}, ["tc"])
    m, b, p = _cf(_dates(5, "2024-01-05"))
    with caplog.at_level(logging.WARNING, logger="btcore.factors.plan"):
        plan.materialize(m, b, p)
    assert any("坍缩因子" in r.message and "无值" in r.message
               for r in caplog.records if r.levelno >= logging.WARNING)
    m0, b0, p0 = _cf(d)
    plan.materialize(m0, b0, p0)
    assert plan.validate_materialization(m0, p0) == []
    mg, bg, pg = _cf(d[:3] + d[-3:])
    plan.materialize(mg, bg, pg)
    issues = plan.validate_materialization(mg, pg)
    assert issues and any("NaN" in i["message"] for i in issues)
    assert all(i["level"] == "warning" for i in issues)
    caplog.clear()
    mm, bb = _mk(_dates(40, "2024-01-01"), "ABC"), _mk(_dates(25, "2024-01-01"), "ABCDE", seed=2)
    pp = plan.build_factor_plan(_NODES, ["rel_mom", "mom_z"])
    for n in (n for n in pp["topo"] if n in pp["breadth"]):
        bb[n] = eval_spec(bb, _NODES[n])
    with caplog.at_level(logging.WARNING, logger="btcore.factors.plan"):
        for n, k in pp["collapse"].items():
            plan._project(mm, bb, n, k)
    assert any("坍缩因子" in r.message for r in caplog.records)

def test_validate_materialization_cases(caplog):
    d500 = _dates(500, "2024-01-01")
    m5, b5 = _mk(d500, "ABC"), _mk(d500, "ABCDE", seed=2)
    p5 = plan.build_factor_plan(_NODES, ["rel_mom", "mom_z"])
    plan.materialize(m5, b5, p5)
    assert all(i["level"] != "warning" for i in plan.validate_materialization(m5, p5))
    d40 = _dates(40, "2024-01-01")
    m4, b4 = _mk(d40, "ABC"), _mk(d40, "ABCDE", seed=2)
    plan.materialize(m4, b4, p5)
    m4.loc[m4.index[:200], "pct_above_ma20"] = np.nan
    assert any("NaN" in i["message"] for i in plan.validate_materialization(m4, p5))
    d10 = _dates(10, "2024-01-01")
    mw, pw = _ck_mat(d10, d10[-3:])
    with caplog.at_level(logging.INFO, logger="btcore.factors.plan"):
        assert plan.validate_materialization(mw, pw) == []
    assert any("无值" in r.getMessage() and "预热" in r.getMessage()
               for r in caplog.records if r.levelno == logging.INFO)
    mg, pg = _ck_mat(d10, d10[:3] + d10[-3:])
    assert any(i["level"] == "warning" and "无值" in i["message"]
               for i in plan.validate_materialization(mg, pg))
    caplog.clear()
    mm, pm = _ck_mat(_dates(6, "2024-01-01"))
    mm.loc[mm.index.get_level_values("symbol") == "A", "ck"] = np.nan
    with caplog.at_level(logging.INFO, logger="btcore.factors.plan"):
        assert plan.validate_materialization(mm, pm) == []
    info = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any("掩码" in x for x in info) and not any("无值" in x for x in info)
    ma, pa = _ck_mat(d10)
    ma["ck"] = np.nan
    assert any(i["level"] == "warning" and "无值" in i["message"]
               for i in plan.validate_materialization(ma, pa))
    mn = _mk(d10, "ABC").assign(evt=np.nan)
    pn = plan.build_factor_plan({"f": {"expr": "evt + 0"}}, ["f"])
    plan.materialize(mn, None, pn)
    assert mn["f"].isna().all() and any(
        i["level"] == "warning" and "全窗口无值" in i["message"]
        for i in plan.validate_materialization(mn, pn)
    )
    mv = _mk(d10, "ABC")
    pv = plan.build_factor_plan({"f": {"expr": "close_hfq / close_hfq"}}, ["f"])
    plan.materialize(mv, None, pv)
    assert plan.validate_materialization(mv, pv) == []

@pytest.mark.parametrize("col,kw,drop", [
    ("industry", {}, False), ("sector", {"group_col": "sector"}, False), ("industry", {}, True),
])
def test_project_group_key(col, kw, drop):
    idx = _idx(["20240603", "20240604"], "AB")
    m = pd.DataFrame({"close": [10., 20.] * 2, col: ["X", "Y"] * 2}, index=idx)
    b = pd.DataFrame({"f": [1., 2.] * 2, col: ["X", "Y"] * 2}, index=idx)
    if drop:
        with pytest.raises(ValueError, match="组键列"):
            plan._project(m, b.drop(columns=[col]), "f", "group", **kw)
    else:
        plan._project(m, b, "f", "group", **kw)
        assert m["f"].tolist() == [1.0, 2.0, 1.0, 2.0]
