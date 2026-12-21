"""Tests for StockFilter (industry, index_universe, ST, loss, soft fallbacks) and audit."""
import logging

import pandas as pd
import pytest

from btcore.filters import (
    _INDEX_SNAPSHOT_CACHE,
    StockFilter,
    audit_loss_coverage,
    resolve_index_universe,
)

_BASE = {"exclude_st": False, "exclude_new_stock": False, "exclude_loss": False,
         "exclude_boards": [], "min_price": 0}
_IDX, _NAN = ["000300.SH", "000905.SH"], float("nan")
_THREE = ("000001.SZ", "600036.SH", "300750.SZ")


class StubBackend:
    def __init__(self, industry_map=None, index_members=None, st_map=None):
        self._ind, self._mem, self._st = industry_map or {}, index_members or {}, st_map or {}
        self.calls = 0

    def get_stock_industries(self, ts_codes):
        self.calls += 1
        return {c: self._ind[c] for c in ts_codes if c in self._ind}

    def get_st_map(self, from_date): return dict(self._st)
    def get_recent_listings(self, cutoff_days=60, as_of=None): return set()
    def get_index_members(self, index_codes, start, end):
        self.calls += 1
        return dict(self._mem)


class BareBackend:
    pass


def make_bar(symbol, **kw): return {"symbol": symbol, "close": 10.0, "pe_ttm": 15.0, **kw}
def _bars(*syms): return {s: make_bar(s) for s in syms}
def _flt(be, start="20240601", **rules): return StockFilter(be, start, {**_BASE, **rules})


class TestExcludeIndustries:
    def test_exclude_banks(self):
        be = StubBackend({"600036.SH": "银行", "600519.SH": "食品饮料", "601398.SH": "银行"})
        res = _flt(be, exclude_industries=["银行"]).filter(
            _bars("600036.SH", "600519.SH", "601398.SH"), "20240603")
        assert set(res) == {"600519.SH"}

    def test_empty_exclude_list_noop(self):
        be = StubBackend({"600036.SH": "银行", "600519.SH": "食品饮料"})
        assert len(_flt(be, exclude_industries=[]).filter(
            _bars("600036.SH", "600519.SH"), "20240603")) == 2

    def test_industry_map_lazy_loads_once(self):
        be = StubBackend({"600036.SH": "银行"})
        f = _flt(be, exclude_industries=["银行"])
        f.filter(_bars("600036.SH"), "20240603")
        f.filter(_bars("600036.SH"), "20240604")
        assert be.calls == 1


class TestIndexUniverse:
    def test_membership_by_snapshot(self):
        be = StubBackend(index_members={
            "20240531": {"000001.SZ", "600036.SH"}, "20240628": {"000001.SZ", "300750.SZ"}})
        f = _flt(be, index_universe=_IDX)
        assert set(f.filter(_bars(*_THREE), "20240603")) == {"000001.SZ", "600036.SH"}
        assert set(f.filter(_bars(*_THREE), "20240627")) == {"000001.SZ", "600036.SH"}
        assert set(f.filter(_bars(*_THREE), "20240628")) == {"000001.SZ", "300750.SZ"}

    def test_before_first_snapshot_uses_first(self):
        f = _flt(StubBackend(index_members={"20240531": {"000001.SZ"}}),
                 start="20240506", index_universe=_IDX)
        assert set(f.filter(_bars(*_THREE), "20240506")) == {"000001.SZ"}

    def test_empty_snapshot_fail_open(self):
        res = _flt(StubBackend(), index_universe=_IDX).filter(_bars(*_THREE), "20240603")
        assert set(res) == set(_THREE)

    def test_same_window_queries_backend_once(self):
        _INDEX_SNAPSHOT_CACHE.clear()
        be = StubBackend(index_members={"20240531": {"000001.SZ", "600036.SH"}})
        assert resolve_index_universe(be, _IDX, "20240601", "20240630") is not None
        f = StockFilter(be, "20240601", {"index_universe": _IDX}, "20240630")
        assert set(f.filter(_bars("000001.SZ", "600036.SH"), "20240603")) == {
            "000001.SZ", "600036.SH"}
        assert be.calls == 1

    def test_different_window_queries_again(self):
        _INDEX_SNAPSHOT_CACHE.clear()
        be = StubBackend(index_members={"20240531": {"000001.SZ"}})
        resolve_index_universe(be, _IDX, "20240601", "20240630")
        resolve_index_universe(be, _IDX, "20250101", "20250131")
        assert be.calls == 2


class TestRulesAndLoss:
    @pytest.mark.parametrize("rule, warn", [
        ({"exclude_st": True}, "ST 过滤不生效"),
        ({"exclude_new_stock": True}, "次新股过滤不生效"),
        ({"exclude_industries": ["银行"]}, "行业过滤不生效"),
        ({"index_universe": ["000300.SH"]}, "白名单规则不生效"),
    ])
    def test_soft_fallback_missing_backend_methods(self, caplog, rule, warn):
        bars = _bars("000001.SZ", "600036.SH")
        assert set(_flt(BareBackend(), **rule).filter(bars, "20240603")) == set(bars)
        assert warn in caplog.text

    @pytest.mark.parametrize("rules, forbidden", [({}, None), ({"min_price": 5.0}, "exclude_loss")])
    def test_defaults_off_no_filter_no_warning(self, caplog, rules, forbidden):
        f = StockFilter(StubBackend(st_map={"20240603": {"600036.SH"}}), "20240601", rules)
        with caplog.at_level(logging.WARNING):
            res = f.filter(_bars("600036.SH", "600519.SH"), "20240603")
        assert set(res) == {"600036.SH", "600519.SH"}
        assert (caplog.text == "") if forbidden is None else (forbidden not in caplog.text)

    def test_exclude_st_daily_snapshot_semantics(self):
        f, bars = _flt(StubBackend(st_map={"20240603": {"600036.SH"}}), exclude_st=True), _bars(
            "600036.SH", "600519.SH")
        assert set(f.filter(bars, "20240603")) == {"600519.SH"}
        assert set(f.filter(bars, "20240604")) == {"600036.SH", "600519.SH"}

    @pytest.mark.parametrize("bars, expected", [
        ({"600001.SH": make_bar("600001.SH", eps=-0.5, pe_ttm=250.0),
          "600002.SH": make_bar("600002.SH", eps=1.2, pe_ttm=8.3)}, {"600002.SH"}),
        ({"600001.SH": make_bar("600001.SH", pe_ttm=-3.0),
          "600002.SH": make_bar("600002.SH", pe_ttm=15.0)}, {"600002.SH"}),
        ({"600001.SH": make_bar("600001.SH", eps=-1.0, pe_ttm=41099.0)}, set()),
        ({"600001.SH": make_bar("600001.SH", eps=_NAN, pe_ttm=-3.0),
          "600002.SH": make_bar("600002.SH", eps=_NAN, pe_ttm=15.0),
          "600003.SH": make_bar("600003.SH", eps=None, pe_ttm=None)}, {"600002.SH", "600003.SH"}),
    ])
    def test_exclude_loss(self, bars, expected):
        assert set(_flt(StubBackend(), exclude_loss=True).filter(bars, "20240603")) == expected

    @pytest.mark.parametrize("bar, tokens", [
        ({"symbol": "600001.SH", "close": 10.0}, ("本次不做亏损过滤", "filter_rules")),
        ({"symbol": "600001.SH", "close": 10.0, "pe_ttm": 8.0}, ("回退 pe_ttm<=0", "不做亏损过滤")),
    ])
    def test_exclude_loss_warnings(self, caplog, bar, tokens):
        with caplog.at_level(logging.WARNING):
            _flt(StubBackend(), exclude_loss=True).filter({"600001.SH": bar}, "20240603")
        assert all(tok in caplog.text for tok in tokens)


def _audit(caplog, rows, cols=("trade_date", "symbol", "close", "eps"), rules=None):
    df = pd.DataFrame(rows, columns=list(cols)).set_index(["trade_date", "symbol"]).sort_index()
    with caplog.at_level(logging.WARNING):
        audit_loss_coverage(df, {"exclude_loss": True} if rules is None else rules,
                            "20240603", "20240604")
    return caplog.text


class TestLossCoverageAudit:
    def test_audit_reports_gap_once_with_counts(self, caplog):
        txt = _audit(caplog, [
            ("20240603", "600001.SH", 10.0, -0.5), ("20240603", "600002.SH", 10.0, None),
            ("20240603", "830001.BJ", 5.0, _NAN), ("20240604", "600001.SH", 10.0, 0.3),
            ("20240604", "600009.SH", _NAN, _NAN)])
        assert all(t in txt for t in ("2 行有行情样本 eps 缺失", "2 只股票", "北交所 1 行"))

    def test_audit_no_close_column_counts_all_rows(self, caplog):
        assert "1 行有行情样本 eps 缺失" in _audit(caplog, [("20240603", "600002.SH", None)],
                                                cols=("trade_date", "symbol", "eps"))

    def test_audit_silent_when_rule_off_or_no_gap(self, caplog):
        row = [("20240603", "600001.SH", 10.0, -0.5)]
        assert _audit(caplog, row, rules={}) == "" and _audit(caplog, row) == ""

    def test_audit_silent_when_column_absent(self, caplog):
        assert _audit(caplog, [("20240603", "600001.SH", 10.0)],
                      cols=("trade_date", "symbol", "close")) == ""

    def test_audit_window_filter_excludes_lookback_rows(self, caplog):
        assert _audit(caplog, [("20240501", "600001.SH", 10.0, None),
                               ("20240603", "600002.SH", 10.0, 0.3)]) == ""
