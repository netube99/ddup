"""Factor subsystem review tests: collapse where-mask preservation and logging."""

import logging

import pandas as pd
import pytest

from btcore.factors import plan
from tests.test_factor_library import _dates, _idx

_DATES = _dates(4, "2024-01-01")
_FLAG = {"A": 0.0, "B": 1.0, "C": 1.0}

def _panels(main_syms, industry=False):
    def _mk(syms):
        idx = _idx(_DATES, syms)
        df = pd.DataFrame({"close_hfq": 10.0, "flag": idx.get_level_values("symbol").map(_FLAG)},
                          index=idx)
        if industry:
            df["industry"] = idx.get_level_values("symbol").map({"A": "I1", "B": "I1", "C": "I2"})
        return df
    return _mk(main_syms), _mk(["A", "B", "C"])

def _cf():
    p = plan.build_factor_plan({"cf": {"expr": "mean(close_hfq)", "where": "flag > 0"}}, ["cf"])
    return (*_panels(["A", "B"]), p)

def test_project_preserves_where_mask():
    main, breadth, p = _cf()
    plan.materialize(main, breadth, p)
    assert pd.isna(main.loc[(_DATES[0], "A"), "cf"]) and pd.isna(main.loc[(_DATES[-1], "A"), "cf"])
    assert main.loc[(_DATES[0], "B"), "cf"] == pytest.approx(10.0)
    assert main["cf"].dropna().groupby(level="trade_date").nunique().eq(1).all()
    mg, bg = _panels(["A", "B", "C"], industry=True)
    nodes = {"cg": {"expr": "group_mean(close_hfq, industry)", "where": "flag > 0"}}
    plan.materialize(mg, bg, plan.build_factor_plan(nodes, ["cg"]))
    assert pd.isna(mg.loc[(_DATES[0], "A"), "cg"])
    assert mg.loc[(_DATES[0], "B"), "cg"] == pytest.approx(10.0)
    assert mg.loc[(_DATES[0], "C"), "cg"] == pytest.approx(10.0)

def test_project_mask_logging_semantics(caplog):
    main, breadth, p = _cf()
    with caplog.at_level(logging.WARNING, logger="btcore.factors.plan"):
        plan.materialize(main, breadth, p)
    assert not any("无值" in str(r.message) for r in caplog.records)
    with caplog.at_level(logging.INFO, logger="btcore.factors.plan"):
        assert plan.validate_materialization(main, p) == []
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any("掩码" in m for m in msgs) and not any("无值" in m for m in msgs)
    main.loc[main.index.get_level_values("trade_date") == _DATES[2], "cf"] = float("nan")
    with caplog.at_level(logging.WARNING, logger="btcore.factors.plan"):
        plan.validate_materialization(main, p)
    assert any("无值" in str(r.message) for r in caplog.records)
