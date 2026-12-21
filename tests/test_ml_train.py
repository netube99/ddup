"""Training pipeline tests: train_panel, train_guard, determinism, export, and CLI."""

import hashlib
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

import btcore.ml.export as export_mod
import scripts.ml_train as mt
from btcore.ml import runtime as ml_runtime
from btcore.ml.export import export_model
from btcore.ml.spec import ModelSpec
from btcore.ml.trainer import TrainResult, train_guard, train_panel

_FEATS = ["mom20", "turnover_rate", "vol_z"]

def _req(*pkgs):
    mods = [pytest.importorskip(p, reason=f"需要 {p}") for p in pkgs]
    return mods[0] if len(mods) == 1 else mods

def _dates(n, start="2024-01-02"):
    return pd.date_range(start, periods=n).strftime("%Y%m%d").tolist()

def _panel(n_dates=40, n_syms=15, seed=7):
    rng = np.random.RandomState(seed)
    idx = pd.MultiIndex.from_product(
        [_dates(n_dates), [f"S{i:03d}" for i in range(n_syms)]], names=["trade_date", "symbol"]
    )
    n = len(idx)
    df = pd.DataFrame({"mom20": rng.randn(n), "turnover_rate": rng.rand(n) * 5,
                       "vol_z": rng.randn(n) * 2}, index=idx)
    df.loc[rng.rand(n) < 0.05, "mom20"] = np.nan
    df.iloc[::97, 2], df.iloc[::101, 2] = np.inf, -np.inf
    return df

def _labels(panel, seed=11):
    fwd = panel.groupby(level="trade_date")["mom20"].rank(pct=True) * 0.01 + (
        np.random.RandomState(seed).randn(len(panel)) * 0.001
    )
    df = pd.DataFrame({"fwd_ret": fwd}, index=panel.index)
    df["label"] = df.groupby(level="trade_date")["fwd_ret"].rank(pct=True)
    return df

def _guard(n_dates=30, per_day=6, seed=3):
    rng = np.random.RandomState(seed)
    return pd.DataFrame([
        {"trade_date": d, "mom20": rng.randn(), "turnover_rate": rng.rand() * 5,
         "label": int(rng.rand() < 0.3)}
        for d in _dates(n_dates, "2024-03-01") for _ in range(per_day)
    ])

def _scaled_x(panel, res, n=20):
    x = panel[_FEATS].astype(np.float64).head(n).to_numpy()
    return np.nan_to_num((x - np.asarray(res.scaler_mean)) / np.asarray(res.scaler_std), nan=0.0)

def _export(res, spec, verify, label=None, window=None):
    return export_model(res, spec, spec.artifact,
                        label=label or {"type": "xs_fwdret", "horizon": 5},
                        train_window=window or ["20240101", "20240301"], verify_rows=verify)

@pytest.fixture(scope="module")
def panel_fit():
    _req("xgboost")
    p = _panel()
    return p, train_panel(p, _FEATS, _labels(p), horizon=5)

def _run_cli(tmp_path, monkeypatch, doc, snapshots, fake_train=None):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump(doc), encoding="utf-8")
    class _Backend:
        def close(self): pass
    class _Provider:
        backend = _Backend()
    monkeypatch.setattr(mt.cli_common, "make_provider", lambda: _Provider())
    monkeypatch.setattr(mt, "resolve_index_snapshots", lambda *a, **k: snapshots)
    monkeypatch.setattr(mt, "_train_panel", fake_train or (lambda *a, **k: 0))
    monkeypatch.setattr(sys, "argv", [
        "ml_train.py", str(cfg), "--model", "m", "--start", "20240101", "--end", "20240630",
    ])
    return mt.main()

def test_train_panel_smoke_and_min_samples(panel_fit):
    panel, res = panel_fit
    assert 0 < res.n_train and 0 < res.n_test and res.n_train + res.n_test <= len(panel)
    assert len(res.scaler_mean) == len(res.scaler_std) == 3
    assert np.isfinite(res.scaler_mean).all() and np.isfinite(res.scaler_std).all()
    assert {"ic_mean", "icir"} <= set(res.metrics)
    assert {"long_short", "layer_mean"} <= set(res.metrics["layered"])
    assert np.isfinite(res.model.predict(_scaled_x(panel, res))).all()
    small = _panel(n_dates=10, n_syms=5)
    with pytest.raises(ValueError, match="训练样本过少"):
        train_panel(small, _FEATS, _labels(small), horizon=5)

def test_train_guard_smoke_min_pos_and_pos_rate():
    _req("xgboost")
    res = train_guard(_guard(), ["mom20", "turnover_rate"], lookahead=3)
    assert res.n_train > 0 and res.n_test > 0 and len(res.scaler_mean) == 2
    assert np.isfinite(res.scaler_mean).all()
    assert {"auc", "precision@0.5", "recall@0.5", "pos_rate_train"} <= set(res.metrics)
    assert res.metrics["pos_rate_train"] == pytest.approx(0.3, abs=0.05)
    assert res.metrics["recall@0.5"] >= 0.0
    few = _guard(seed=99)
    few["label"] = 0
    few.loc[few.sample(frac=0.05, random_state=1).index, "label"] = 1
    with pytest.raises(ValueError, match="正样本过少"):
        train_guard(few, ["mom20", "turnover_rate"], lookahead=3)
    uniq = _dates(20, "2024-03-01")
    seg = pd.DataFrame([{"trade_date": d, "mom20": float(k), "turnover_rate": float(k),
                         "label": int(d < uniq[16] and k < 5)}
                        for d in uniq for k in range(10)])
    assert train_guard(seg, ["mom20", "turnover_rate"], lookahead=3).metrics[
        "pos_rate_train"
    ] == pytest.approx(0.5)

def test_training_deterministic():
    xgb, panel, g = _req("xgboost"), _panel(), _guard()
    lab = _labels(panel)
    with xgb.config_context(nthread=1):
        r1 = train_panel(panel, _FEATS, lab, horizon=5)
        r2 = train_panel(panel, _FEATS, lab, horizon=5)
        g1 = train_guard(g, ["mom20", "turnover_rate"], lookahead=3)
        g2 = train_guard(g, ["mom20", "turnover_rate"], lookahead=3)
    assert r1.scaler_mean == pytest.approx(r2.scaler_mean)
    assert r1.scaler_std == pytest.approx(r2.scaler_std)
    for k in ("ic_mean", "icir", "ic_pos_ratio"):
        assert r1.metrics[k] == pytest.approx(r2.metrics[k])
    assert r1.metrics["layered"]["long_short"] == pytest.approx(r2.metrics["layered"]["long_short"])
    assert (r1.n_train, r1.n_test) == (r2.n_train, r2.n_test)
    np.testing.assert_array_equal(
        r1.model.predict(_scaled_x(panel, r1)), r2.model.predict(_scaled_x(panel, r1))
    )
    for k in ("auc", "recall@0.5"):
        assert g1.metrics[k] == pytest.approx(g2.metrics[k])
    assert g1.scaler_mean == pytest.approx(g2.scaler_mean)
    assert (g1.n_train, g1.n_test) == (g2.n_train, g2.n_test)

def test_export_panel_roundtrip_and_atomic_verify(tmp_path, monkeypatch, panel_fit):
    _req("xgboost", "onnxmltools", "onnxruntime")
    panel, res = panel_fit
    spec = ModelSpec(name="m", artifact=str(tmp_path / "m.onnx"), features=list(_FEATS))
    verify = panel[_FEATS].astype(float).to_numpy()[:32]
    onnx_p, meta_p = _export(res, spec, verify)
    loaded = ModelSpec.from_dict("m", {"artifact": "m.onnx"}, str(tmp_path))
    meta = json.loads(Path(meta_p).read_text())
    assert loaded.artifact == onnx_p and loaded.feature_order == _FEATS
    assert not list(tmp_path.glob("*.tmp"))
    assert meta["artifact_sha256"] == hashlib.sha256(Path(onnx_p).read_bytes()).hexdigest()
    assert meta["version"] == 3 and meta["n_trees"] >= 1
    if "best_iteration" in meta:
        assert meta["n_trees"] == meta["best_iteration"] + 1
    x = panel[_FEATS].astype(np.float32).to_numpy()[:20]
    np.testing.assert_allclose(ml_runtime._run_batch(loaded, x),
                               res.model.predict(ml_runtime._apply_scaler(loaded, x)), atol=1e-4)
    old_o, old_m = tmp_path / "m.onnx", tmp_path / "m.meta.json"
    old_o.write_bytes(b"OLD-ONNX")
    old_m.write_text("OLD-META", encoding="utf-8")
    def boom(*a, **k): raise RuntimeError("verify boom")
    monkeypatch.setattr(export_mod, "_verify", boom)
    with pytest.raises(RuntimeError, match="verify boom"):
        _export(res, spec, verify)
    assert old_o.read_bytes() == b"OLD-ONNX" and old_m.read_text(encoding="utf-8") == "OLD-META"
    assert not list(tmp_path.glob("*.tmp"))

def test_export_guard_and_no_early_stopping(tmp_path):
    xgb, _, _ = _req("xgboost", "onnxmltools", "onnxruntime")
    s = _guard().assign(hold_days=lambda df: np.arange(len(df)) % 7)
    cols = ["mom20", "turnover_rate", "hold_days"]
    res = train_guard(s, cols, lookahead=3)
    spec = ModelSpec(name="g", artifact=str(tmp_path / "g.onnx"),
                     features=["mom20", "turnover_rate"], state_features=["hold_days"])
    v = s[cols].astype(float).to_numpy()[:32]
    _export(res, spec, v, {"type": "trend_break", "lookahead": 3}, ["20240301", "20240430"])
    loaded = ModelSpec.from_dict("g", {"artifact": "g.onnx"}, str(tmp_path))
    x = v.astype(np.float32)
    assert loaded.scope == "holding"
    np.testing.assert_allclose(ml_runtime._run_batch(loaded, x),
                               res.model.predict_proba(ml_runtime._apply_scaler(loaded, x))[:, 1],
                               atol=1e-4)
    xm = np.random.RandomState(0).randn(200, 3)
    r_no = TrainResult(model=xgb.XGBRegressor(n_estimators=5, max_depth=2).fit(xm, xm[:, 0]),
                       scaler_mean=[0.0] * 3, scaler_std=[1.0] * 3)
    _, mp = _export(r_no, ModelSpec(name="m", artifact=str(tmp_path / "m.onnx"),
                    features=list(_FEATS)), xm, window=["20240101", "20240201"])
    meta = json.loads(Path(mp).read_text())
    assert "best_iteration" not in meta and meta["n_trees"] == 5

def test_ml_train_warns_when_index_snapshots_empty(tmp_path, monkeypatch, capsys):
    doc = {"models": {"m": {"artifact": "m.onnx", "features": {"factors": ["mom20"]}}},
           "filter_rules": {"index_universe": ["000300.SH"]}}
    assert _run_cli(tmp_path, monkeypatch, doc, {}) == 0
    out = capsys.readouterr().out
    assert "警告" in out and "全市场" in out

@pytest.mark.parametrize("univ,bm,exp", [
    (["000905.SH"], None, "000905.SH"), (["000300.SH", "000905.SH"], None, "000300.SH"),
    (["000905.SH"], "000852.SH", "000852.SH"), (["000905.SH"], "", None),
])
def test_ml_train_derives_benchmark_like_engine(tmp_path, monkeypatch, univ, bm, exp):
    doc = {"models": {"m": {"artifact": "m.onnx", "features": {"factors": ["mom20"]}}},
           "filter_rules": {"index_universe": univ}}
    if bm is not None:
        doc["config"] = {"benchmark": bm}
    got = {}
    def fake(a, s, be, syms, lib, bench, pit_members=None):
        got["bm"] = bench
        return 0
    assert _run_cli(tmp_path, monkeypatch, doc, {univ[0]: {"600000.SH"}}, fake) == 0
    assert got["bm"] == exp
