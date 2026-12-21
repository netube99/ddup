"""btcore.strategy_loader tests: YAML loading, validation, and programmatic build_strategy."""
from types import SimpleNamespace

import pandas as pd
import pytest

from btcore.factors.library import resolve_spec
from btcore.provider import DataProvider
from btcore.strategy import Strategy
from btcore.strategy_loader import build_strategy, load_strategy
from btcore.strategy_tools import eval_factor_specs
from strategies.examples.rolling_ranker import RollingRanker
from tests.conftest import MockDataBackend

EXAMPLE_YAML = "strategies/examples/rolling_ranker/config.yaml"
_HEAD = "strategy: strategies.examples.rolling_ranker:RollingRanker\n"
_SNAPS = {"20240531": {"000001.SZ", "600036.SH"}, "20240628": {"600036.SH", "300750.SZ"}}


def _write(tmp_path, body: str) -> str:
    p = tmp_path / "s.yaml"
    p.write_text(body, encoding="utf-8")
    return str(p)


def _stub(snaps):
    return SimpleNamespace(backend=SimpleNamespace(get_index_members=lambda c, s, e: dict(snaps)))


def _rr(cfg=None, **kw): return build_strategy(RollingRanker, config=cfg or {}, **kw)


class _OwnUniverseStrategy(RollingRanker):
    def get_universe(self, provider, start, end): return ["000001.SZ"]


class _OwnFactorUniverseStrategy(RollingRanker):
    def get_factor_universe(self, provider, start, end): return ["000001.SZ"]


def test_load_example_yaml():
    s = load_strategy(EXAMPLE_YAML)
    assert isinstance(s, RollingRanker) and s.config["top_k"] == 5
    assert s.config["conditions"]["stop_loss_pct"] == 0.06
    assert len(s.FACTOR_SPECS) == 2 and s.FILTER_RULES["exclude_st"] is True


def test_factor_specs_resolved_from_library():
    s = load_strategy(EXAMPLE_YAML)
    by = {spec["name"]: spec for spec in s.FACTOR_SPECS}
    assert by["mom20"]["weight"] == 1.0 and by["low_turnover"]["ascending"] is True
    assert s.FACTOR_NODES["mom20"]["expr"] == "roc(close_hfq, 20)"
    assert s.FACTOR_NODES["low_turnover"]["expr"] == "turnover_rate"


def test_specs_and_rules_are_instance_attrs():
    assert load_strategy(EXAMPLE_YAML).FACTOR_SPECS != RollingRanker(config={}).FACTOR_SPECS == []
    assert RollingRanker.FILTER_RULES == {}


@pytest.mark.parametrize("body, match", [
    ("name: x\nconfig: {}\n", "strategy"),
    ("strategy: btcore.strategy_loader:nope\n", "无法导入"),
    ("strategy: btcore.strategy_loader:load_strategy\n", "子类"),
    (_HEAD + 'factor_specs:\n  - name: bad\n    expr: "close_hfq"\n', "library.yaml"),
    (_HEAD + "factor_specs:\n  - factor: nope\n", "未知因子"),
    (_HEAD + "conditions:\n  martingale_pct: 0.5\n", "未知 conditions 键"),
    (_HEAD + "conditions:\n  stop_loss_pct: 1.5\n", r"\(0,1\)"),
    (_HEAD + "factor_specs:\n  - factor: mom20\n    weight: 0\n", "权重和必须为正"),
    (_HEAD + "factor_specs:\n  - factor: mom20\n    weight: 1\n"
     "  - factor: low_turnover\n    weight: -1\n", "权重和必须为正"),
])
def test_load_validation_errors(tmp_path, body, match):
    with pytest.raises(ValueError, match=match):
        load_strategy(_write(tmp_path, body))


def test_custom_factor_library(tmp_path):
    (tmp_path / "lib.yaml").write_text('factors:\n  f:\n    expr: "close_hfq / pre_close"\n',
                                       encoding="utf-8")
    body = _HEAD + "factor_library: lib.yaml\nfactor_specs:\n  - factor: f\n    weight: 2.0\n"
    s = load_strategy(_write(tmp_path, body))
    assert (s.FACTOR_SPECS[0]["name"], s.FACTOR_SPECS[0]["weight"]) == ("f", 2.0)
    assert s.FACTOR_NODES["f"]["expr"] == "close_hfq / pre_close"


@pytest.mark.parametrize("key, hook, own, warn", [
    ("index_universe", "get_universe", "_OwnUniverseStrategy", "白名单规则不生效"),
    ("factor_universe", "get_factor_universe", "_OwnFactorUniverseStrategy", "因子计算域不生效"),
])
class TestUniverseLoading:
    def _load(self, tmp_path, key, ref="strategies.examples.rolling_ranker:RollingRanker"):
        return load_strategy(_write(
            tmp_path, f"strategy: {ref}\nfilter_rules:\n  {key}: ['000300.SH', '000905.SH']\n"))

    def test_key_known(self, tmp_path, key, hook, own, warn):
        assert self._load(tmp_path, key).FILTER_RULES[key] == ["000300.SH", "000905.SH"]

    def test_default_hook_generated(self, tmp_path, key, hook, own, warn):
        assert getattr(self._load(tmp_path, key), hook)(_stub(_SNAPS), "20240603", "20240630") == [
            "000001.SZ", "300750.SZ", "600036.SH"]

    def test_own_hook_not_overridden(self, tmp_path, key, hook, own, warn):
        s = self._load(tmp_path, key, f"tests.test_strategy_loader:{own}")
        assert getattr(s, hook)(_stub(_SNAPS), "20240603", "20240630") == ["000001.SZ"]

    def test_empty_snapshots_return_none(self, tmp_path, key, hook, own, warn):
        assert getattr(self._load(tmp_path, key), hook)(_stub({}), "20240603", "20240630") is None

    def test_missing_method_soft_fallback(self, tmp_path, caplog, key, hook, own, warn):
        s, prov = self._load(tmp_path, key), SimpleNamespace(backend=SimpleNamespace())
        assert getattr(s, hook)(prov, "20240603", "20240630") is None
        assert getattr(s, hook)(prov, "20240603", "20240630") is None
        assert caplog.text.count(warn) == 1


def test_no_factor_universe_falls_back_none():
    assert load_strategy(EXAMPLE_YAML).get_factor_universe(
        _stub({}), "20240603", "20240630") is None


@pytest.mark.parametrize("bad", [
    'index_universe: "000905.SH"', 'index_universe: ["000905.SH", 300]',
    'factor_universe: "000300.SH"', 'index_universe: ["", "000905.SH"]'])
def test_universe_type_mismatch_fails_fast(tmp_path, bad):
    with pytest.raises(ValueError, match="必须是非空字符串列表"):
        load_strategy(_write(tmp_path, f"{_HEAD}filter_rules:\n  {bad}\n"))


class TestBuildStrategy:
    def test_minimal(self):
        s = _rr({"top_k": 3})
        assert isinstance(s, RollingRanker) and s.config["top_k"] == 3
        assert (s.FACTOR_SPECS, s.FACTOR_NODES, s.FILTER_RULES) == ([], None, {})

    def test_full(self):
        s = _rr({"initial_capital": 5e5, "top_k": 5, "conditions": {"stop_loss_pct": 0.05}},
                factor_specs=[{"name": "mom20", "weight": 1.0, "ascending": False},
                              {"name": "low_turnover", "weight": 0.5, "ascending": True}],
                filter_rules={"exclude_st": True, "min_price": 5.0})
        by = {spec["name"]: spec for spec in s.FACTOR_SPECS}
        assert s.config["top_k"] == 5 and s.config["conditions"]["stop_loss_pct"] == 0.05
        assert len(s.FACTOR_SPECS) == 2 and by["mom20"]["weight"] == 1.0
        assert not by["mom20"]["ascending"] and by["low_turnover"]["ascending"]
        assert s.FACTOR_NODES["mom20"]["expr"] == "roc(close_hfq, 20)"
        assert s.FILTER_RULES["exclude_st"] is True

    def test_custom_library(self):
        s = _rr(factor_specs=[{"name": "f", "weight": 2.0}],
                factor_library={"f": {"expr": "close_hfq / pre_close", "ascending": True}})
        assert (s.FACTOR_SPECS[0]["name"], s.FACTOR_SPECS[0]["weight"]) == ("f", 2.0)
        assert s.FACTOR_NODES["f"]["expr"] == "close_hfq / pre_close"

    def test_unknown_factor(self):
        with pytest.raises(ValueError, match="未知因子"):
            _rr(factor_specs=[{"name": "nope"}])

    def test_specs_are_instance_attrs(self):
        s1 = _rr(factor_specs=[{"name": "mom20", "weight": 1.0}])
        assert s1.FACTOR_SPECS != RollingRanker(config={}).FACTOR_SPECS == []
        assert RollingRanker.FILTER_RULES == {}

    def test_equivalent_to_yaml(self):
        fy = load_strategy(EXAMPLE_YAML)
        fd = _rr(
            {"initial_capital": 1e6, "max_positions": 10, "top_k": 5, "cooldown_days": 3,
             "commission_rate": 0.0002, "stamp_tax_rate": 0.0005, "slippage_ticks": 2,
             "execution_price": "open", "conditions": {
                 "stop_loss_pct": 0.06, "take_profit_pct": 0.25, "trailing_pct": 0.08}},
            factor_specs=[{"name": "mom20", "weight": 1.0, "ascending": False},
                          {"name": "low_turnover", "weight": 0.5, "ascending": True}],
            filter_rules={"exclude_st": True, "exclude_new_stock": True, "exclude_loss": True,
                          "exclude_boards": ["BJ"], "min_price": 3.0})
        assert fd.config["top_k"] == fy.config["top_k"] and fd.FILTER_RULES == fy.FILTER_RULES
        assert fd.FACTOR_NODES["mom20"]["expr"] == fy.FACTOR_NODES["mom20"]["expr"]
        assert len(fd.FACTOR_SPECS) == len(fy.FACTOR_SPECS)

    def test_materialize_only_resolves(self):
        sp = resolve_spec({"factor": "mom20", "materialize_only": True})
        assert (sp["materialize_only"], sp["name"], sp["weight"]) == (True, "mom20", 1.0)

    def test_materialize_only_defaults_false(self):
        assert resolve_spec({"factor": "mom20", "weight": 2.0})["materialize_only"] is False

    def test_build_strategy_validates_conditions_programmatic(self):
        with pytest.raises(ValueError, match="未知 conditions 键"):
            _rr({"conditions": {"stop_loss": 0.1}})

    def test_build_strategy_does_not_mutate_config(self):
        cfg = {"initial_capital": 100000}
        assert _rr(cfg).config["initial_capital"] == 100000 and cfg == {"initial_capital": 100000}

    def test_resolve_spec_rejects_bad_types(self):
        for k, bad in (("weight", "0.5"), ("ascending", "false"), ("materialize_only", "true")):
            with pytest.raises(ValueError, match=k):
                resolve_spec({"factor": "mom20", k: bad})

    def test_factor_universe_wiring(self):
        s = _rr(filter_rules={"factor_universe": ["000300.SH"]})
        assert s.FILTER_RULES["factor_universe"] == ["000300.SH"]
        assert s.get_factor_universe(SimpleNamespace(backend=SimpleNamespace()),
                                     "20240603", "20240630") is None

    def test_factor_universe_absent(self):
        assert _rr().get_factor_universe(_stub({}), "20240603", "20240630") is None

    def test_all_materialize_only_not_blocked(self):
        s = _rr(factor_specs=[{"name": "mom20", "weight": 0.0, "materialize_only": True}])
        assert s.FACTOR_SPECS[0]["materialize_only"] is True


class TestBaseDefaultWiring:
    class _Decl(Strategy):
        def select(self, bars, snap, provider): return {"buy": [], "sell": []}

    def test_default_calc_conditions_delegates_conditions(self):
        assert self._Decl(config={"conditions": {"stop_loss_pct": 0.1}}).calc_conditions(
            "000001.SZ", 10.0, {"close": 10.0}, 5) == [{"type": "STOP_LOSS", "price": 9.0}]

    def test_on_start_builds_filter_from_filter_rules(self):
        s = self._Decl(config={}, filter_rules={"exclude_st": True})
        s.on_start(DataProvider(MockDataBackend()), "20240601", "20240630")
        assert s._filter is not None
        assert isinstance(s.filter_bars({"000001.SZ": {"close": 10.0}}, "20240603"), dict)

    def test_no_filter_rules_filter_bars_passthrough(self):
        s, bars = self._Decl(config={}), {"000001.SZ": {"close": 10.0}}
        s.on_start(DataProvider(MockDataBackend()), "20240601", "20240630")
        assert s._filter is None and s.filter_bars(bars, "20240603") is bars

    def test_filter_bars_fails_fast_when_on_start_not_wired(self):
        class _NoSuper(Strategy):
            def select(self, bars, snap, provider): return {"buy": [], "sell": []}
            def on_start(self, provider, first_date, end_date=None): pass
        with pytest.raises(RuntimeError, match="super"):
            _NoSuper(config={}, filter_rules={"exclude_st": True}).filter_bars(
                {"000001.SZ": {"close": 10.0}}, "20240603")


class TestEvalFactorSpecs:
    def test_eval_factor_specs_materialize_only(self):
        df = pd.DataFrame({"mom20": [0.05, -0.02, 0.10, 0.03], "b": [0.65] * 4}, index=list("ABCD"))
        fdf, sc = eval_factor_specs(df, [{"name": "mom20", "weight": 1.0, "ascending": False},
                                         {"name": "b", "weight": 1.0, "materialize_only": True}])
        assert list(fdf.columns) == ["mom20", "b"]
        assert (sc["A"], sc["C"], sc["B"]) == (0.75, 1.0, 0.25)

    def test_eval_factor_specs_all_materialize_only_uniform(self):
        fdf, sc = eval_factor_specs(pd.DataFrame({"b": [0.5, 0.5]}, index=list("AB")),
                                    [{"name": "b", "weight": 1.0, "materialize_only": True}])
        assert list(fdf.columns) == ["b"] and (sc == 1.0).all()

    def test_eval_factor_specs_mixed_weights_independent(self):
        df = pd.DataFrame({"a": [0.3, 0.1, 0.2], "b": [100, 200, 300]}, index=list("XYZ"))
        fdf, sc = eval_factor_specs(df, [{"name": "a", "weight": 0.5, "ascending": False},
                                         {"name": "b", "weight": 999.0, "materialize_only": True}])
        assert (sc["X"], sc["Z"], sc["Y"]) == (1.0, pytest.approx(2 / 3), pytest.approx(1 / 3))
        assert "b" in fdf.columns

    def test_eval_factor_specs_nonpositive_total_weight_raises(self):
        df = pd.DataFrame({"a": [0.3, 0.1, 0.2]}, index=list("XYZ"))
        for sp in ([{"name": "a", "weight": -1.0}],
                   [{"name": "a", "weight": 1.0}, {"name": "a", "weight": -1.0}]):
            with pytest.raises(ValueError, match="权重和必须为正"):
                eval_factor_specs(df, sp)

    def test_eval_factor_specs_empty_specs_still_uniform(self):
        assert (eval_factor_specs(pd.DataFrame({"a": [0.3]}, index=["X"]), [])[1] == 1.0).all()
