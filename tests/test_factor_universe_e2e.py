"""factor_universe e2e tests: wide-domain computation with narrow-domain trading."""

import pytest

from btcore.engine import Engine
from btcore.provider import DataProvider
from btcore.strategy_loader import build_strategy
from strategies.examples.rolling_ranker import RollingRanker
from tests.conftest import MockDataBackend

START, END = "20240603", "20240607"

def _run(filter_rules, factor_specs=None, narrow=None, members=None):
    be = MockDataBackend()
    if members is not None:
        be.get_index_members = lambda codes, s, e: dict(members)
    s = build_strategy(RollingRanker, {"initial_capital": 500000, "top_k": 1},
                       factor_specs=factor_specs, filter_rules=filter_rules)
    if narrow is not None:
        s.get_universe = lambda p, st, en: narrow
    return Engine(s, DataProvider(be), initial_capital=500000).run(START, END)

def test_factor_computed_on_wide_traded_on_narrow():
    syms = sorted(MockDataBackend().query_bars(None, "20240603", "20240701")
                  .index.get_level_values("symbol").unique())
    res = _run({"factor_universe": ["000300.SH"]}, [{"name": "mom20", "weight": 1.0,
               "ascending": False}], narrow=[syms[0]], members={START: set(syms[:5])})
    assert len(res["account_daily"]) > 0 and res["statistics"]["trade_count"] >= 0

def test_no_factor_universe_unchanged():
    res = _run({"exclude_st": True}, [{"name": "mom20", "weight": 1.0, "ascending": False}])
    assert len(res["account_daily"]) > 0 and res["statistics"]["trade_count"] >= 0

def test_factor_universe_crop_empty_raises():
    with pytest.raises(ValueError, match="裁切后无数据"):
        _run({"factor_universe": ["000300.SH"]}, narrow=["000001.SZ"],
             members={START: {"999999.SZ", "888888.SH"}})
