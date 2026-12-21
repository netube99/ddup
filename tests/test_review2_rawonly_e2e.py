"""Raw-only panel model e2e and fail-fast guards (F-ML-03)."""

import importlib.util

import pytest

from btcore.engine import Engine
from btcore.ml.dataset import build_panel
from btcore.ml.spec import ModelSpec
from btcore.provider import DataProvider
from btcore.strategy import Strategy
from btcore.strategy_loader import build_strategy
from tests.conftest import MlTopKStrategy, MockDataBackend
from tests.test_ml import _make_model, _query

pytestmark = [
    pytest.mark.skipif(not importlib.util.find_spec(p), reason=f"需要 {p}")
    for p in ("onnxruntime", "xgboost", "onnxmltools")
]
_RAW = ["turnover_rate", "volume_ratio"]

def test_raw_only_panel_model_full_engine_run(tmp_path):
    art = _make_model(tmp_path, "raw_only", [], _RAW)
    strat = build_strategy(
        MlTopKStrategy, {"initial_capital": 1_000_000, "max_positions": 3},
        factor_specs=[{"name": "ml_raw_only", "weight": 1.0}],
        models={"raw_only": {"artifact": str(art)}}, strategy_dir=str(tmp_path),
    )
    assert strat.FACTOR_NODES == {} and strat.MODEL_SPECS[0].scope == "panel"
    assert strat.MODEL_SPECS[0].features == [] and strat.MODEL_SPECS[0].raw_features == _RAW
    db = str(tmp_path / "r.db")
    eng = Engine(strat, DataProvider(MockDataBackend()), db_path=db)
    eng.run("20240603", "20240614")
    fp, col = eng._build_factor_plan(), eng.bars_df["ml_raw_only"]
    assert fp is not None and fp["topo"] == [] and not fp["main_columns"]
    assert not fp["needs"]["market"] and col.notna().all() and col.nunique() > 1
    assert len(eng.strategy.FACTOR_SPECS) == 1 and eng.run_id > 0
    assert _query(db, "SELECT COUNT(*) FROM trade_log")[0][0] > 0
    assert _query(db, "SELECT COUNT(*) FROM ml_predictions WHERE model='raw_only'")[0][0] > 0

def test_raw_only_train_panel_parity(tmp_path):
    art = _make_model(tmp_path, "raw_only", [], _RAW)
    spec = ModelSpec.from_dict("raw_only", {"artifact": str(art)}, str(tmp_path))
    p = build_panel(MockDataBackend(), None, "20240603", "20240614", spec, {})
    assert all(c in p.columns for c in _RAW) and p["turnover_rate"].notna().all()

def test_specs_without_nodes_still_fail_fast():
    class S(Strategy):
        def select(self, bars, snapshot, provider): return {"buy": [], "sell": []}
    s = S(config={}, factor_specs=[{"name": "mom20", "weight": 1.0}])
    assert s.FACTOR_NODES is None
    with pytest.raises(ValueError, match="FACTOR_NODES"):
        Engine(s, DataProvider(MockDataBackend()))._build_factor_plan()

def test_holding_scope_ml_column_still_rejected(tmp_path):
    art = _make_model(tmp_path, "hold_m", ["mom20"], [], ("hold_days",))
    with pytest.raises(ValueError, match="holding scope"):
        build_strategy(MlTopKStrategy, {"initial_capital": 1_000_000},
                       factor_specs=[{"name": "ml_hold_m", "weight": 1.0}],
                       models={"hold_m": {"artifact": str(art)}}, strategy_dir=str(tmp_path))
