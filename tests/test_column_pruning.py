"""preload 列裁剪：required_bar_columns 静态推导 + query_bars 契约 + e2e 等价。"""

import os

import pandas as pd
import pytest

from btcore.engine import Engine, required_bar_columns
from btcore.factors.plan import REQUIRED_BAR_COLUMNS, build_factor_plan
from btcore.provider import DataProvider
from strategies.examples.rolling_ranker import RollingRanker
from tests.conftest import _AUX_TABLES, FIXTURES_DIR, MockDataBackend

_NODES = {"mom20": {"expr": "roc(close_hfq, 20)"}, "low_turnover": {"expr": "turnover_rate"},
          "value": {"expr": "dv_ttm / pb", "where": "pb > 0"}}
_SPECS = [{"name": "mom20", "weight": 1.0, "ascending": False},
          {"name": "low_turnover", "weight": 0.5, "ascending": True},
          {"name": "value", "weight": 1.0, "ascending": False}]
_RULES = {"exclude_st": True, "exclude_new_stock": True, "exclude_loss": True, "min_price": 3.0}
_BASE = set(REQUIRED_BAR_COLUMNS)
_EXTRA = {"turnover_rate", "dv_ttm", "pb", "eps", "pe_ttm"}


def _strat(nodes=None, specs=None, rules=None) -> RollingRanker:
    s = RollingRanker(config={"top_k": 3, "max_positions": 3},
                      factor_specs=list(_SPECS) if specs is None else specs,
                      filter_rules=_RULES if rules is None else rules)
    if s.FACTOR_SPECS:
        s.FACTOR_NODES = _NODES if nodes is None else nodes
    return s


def _cols(s, **kw) -> set[str]:
    return set(required_bar_columns(
        s, build_factor_plan(s.FACTOR_NODES, [x["name"] for x in s.FACTOR_SPECS]), **kw))


def _eng(s) -> Engine:
    return Engine(s, DataProvider(MockDataBackend()), initial_capital=1_000_000, db_path=":memory:")


def _tkey(res) -> list[tuple]:
    return sorted((r.date, r.symbol, r.side, r.shares, round(r.price, 4))
                  for r in res["trade_log"].itertuples())


def test_derivation_and_backend_contract():
    s = _strat()
    assert (cols := _cols(s)) == _BASE | _EXTRA and not {"mom20", "value"} & cols
    assert not {"close_hfq", "open_hfq"} & _cols(
        _strat(nodes={"x": {"expr": "close_hfq / open_hfq"}}, specs=[{"name": "x"}]))
    assert not {"pe_ttm", "eps"} & _cols(_strat(rules={"exclude_st": True}))
    assert {"pe_ttm", "eps"} <= _cols(_strat(rules={"exclude_st": True, "exclude_loss": True}))
    s.REQUIRED_FIELDS = [*s.REQUIRED_FIELDS, "sentiment_score"]
    assert "sentiment_score" in _cols(s)
    assert required_bar_columns(object()) == sorted(REQUIRED_BAR_COLUMNS)
    full_c = required_bar_columns(_strat())
    trimmed = required_bar_columns(_strat(), backend_columns=set(full_c) - {"eps"})
    assert "eps" not in trimmed and "pe_ttm" in trimmed
    s_req = _strat()
    s_req.REQUIRED_FIELDS = {"eps"}
    assert "eps" in required_bar_columns(s_req, backend_columns=set())
    assert required_bar_columns(_strat()) == required_bar_columns(_strat(), backend_columns=None)
    s_bad = _strat()
    s_bad.FACTOR_NODES = None
    with pytest.raises(ValueError, match="FACTOR_NODES"):
        _eng(s_bad).run("20240603", "20240628")
    b = MockDataBackend()
    assert sorted(b.query_bars(None, "20240603", "20240628", ["open", "close"]).columns) == [
        "close", "open"]
    with pytest.raises(ValueError, match="未知列名"):
        b.query_bars(None, "20240603", "20240628", ["open", "nope"])
    expected = {c for t in ("bars", *_AUX_TABLES, "limits")
                for c in pd.read_parquet(os.path.join(FIXTURES_DIR, f"{t}.parquet")).columns}
    assert set(b.query_bars(None, "20240603", "20240628").columns) == (
        expected - {"ts_code", "trade_date", "symbol"})


def test_pruned_matches_full_and_materialize_only(monkeypatch):
    eng = _eng(_strat())
    pruned = eng.run("20240603", "20240628")
    assert set(eng.bars_df.columns) == _BASE | _EXTRA | {
        "open_hfq", "high_hfq", "low_hfq", "close_hfq", "pct_chg", "mom20", "low_turnover", "value"}
    monkeypatch.setattr("btcore.engine.required_bar_columns", lambda *a, **kw: None)
    full = _eng(_strat()).run("20240603", "20240628")
    assert _tkey(pruned) == _tkey(full) and len(pruned["account_daily"]) == len(
        full["account_daily"])
    eng_mo = _eng(_strat(specs=[_SPECS[0], {**_SPECS[1], "materialize_only": True}]))
    eng_mo.run("20240603", "20240628")
    assert {"low_turnover", "mom20"} <= set(eng_mo.bars_df.columns)
