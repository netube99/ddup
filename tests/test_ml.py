"""ML subsystem tests: spec, loader, runtime, engine scopes, and training parity."""

import hashlib
import json
import logging
import warnings

import duckdb
import numpy as np
import pandas as pd
import pytest

from btcore import database
from btcore.engine import Engine
from btcore.factors.library import load_library
from btcore.ml import dataset, labels, metrics, trainer
from btcore.ml import runtime as ml_runtime
from btcore.ml.spec import ModelSpec
from btcore.provider import DataProvider
from btcore.strategy import Strategy
from btcore.strategy_loader import _validate_conditions, build_strategy
from btcore.strategy_tools import ConditionBuilder, bars_to_df
from tests.conftest import (
    MlTopKStrategy,
    MockDataBackend,
    make_bar,
    make_holding,
    make_spec,
    write_meta,
)


def _write_art(tmp_path, name="a.onnx", data=b"x", meta=None, write_m=True):
    art = tmp_path / name
    art.write_bytes(data)
    if write_m:
        write_meta(tmp_path / name.replace(".onnx", ".meta.json"), **(meta or {}))
    return art

def _insert_trade(conn, run_id, row):
    date, sym, side, trig, price, shares = row[:6]
    net = row[6] if len(row) > 6 else price * shares * (1 if side == "SELL" else -1)
    conn.execute(
        "INSERT INTO trade_log (run_id, date, symbol, side, trigger, price, shares,"
        " turnover, commission, net_amount) VALUES (?,?,?,?,?,?,?,0,0,?)",
        (run_id, date, sym, side, trig, price, shares, net),
    )

def _write_run(conn, status="completed"):
    return database.write_run(
        conn, created_at="2024-01-01", strategy="t", start_date="20240101",
        end_date="20240201", initial_capital=1e6, config_json="{}", status=status,
    )

def _db(tmp_path, rows):
    """Create single-run DB; rows = (date, sym, side, trigger, price, shares[, net])."""
    path = tmp_path / "trades.db"
    conn = database.init_backtest_db(str(path))
    rid = _write_run(conn)
    for row in rows:
        _insert_trade(conn, rid, row)
    conn.commit()
    conn.close()
    return str(path)

def _query(db, sql):
    conn = database.connect_result_db(db, read_only=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()

def _make_model(tmp_path, name="m", factors=None, raw=None, state=(), post="none"):
    for pkg in ("onnxruntime", "xgboost", "onnxmltools"):
        pytest.importorskip(pkg, reason=f"需要 {pkg}")
    from onnxmltools import convert_xgboost
    from onnxmltools.convert.common.data_types import FloatTensorType
    from xgboost import XGBClassifier, XGBRegressor

    factors = ["mom20"] if factors is None else list(factors)
    raw = ["turnover_rate"] if raw is None else list(raw)
    n = len(factors) + len(raw) + len(state)
    x = np.random.RandomState(7).randn(400, n).astype(np.float32)
    m = (XGBClassifier(n_estimators=8, max_depth=3).fit(x, (x[:, -1] > 0).astype(np.int32))
         if state else
         XGBRegressor(n_estimators=8, max_depth=3).fit(x, x[:, 0] * 0.8 - x[:, 1] * 0.2))
    blob = convert_xgboost(
        m, initial_types=[("float_input", FloatTensorType([None, n]))], target_opset=15
    ).SerializeToString()
    art = tmp_path / f"{name}.onnx"
    art.write_bytes(blob)
    write_meta(
        tmp_path / f"{name}.meta.json", name=name, features={"factors": factors, "raw": raw},
        state_features=list(state), post_transform=post, scaler_mean=[0.0] * n,
        scaler_std=[1.0] * n, artifact_sha256=hashlib.sha256(blob).hexdigest(),
    )
    return art

def _load_model(tmp_path, name="m", n_features=2, state=(), post="none"):
    f = ["mom20"] if n_features >= 1 else []
    r = ["turnover_rate"] if n_features >= 2 else []
    art = _make_model(tmp_path, name, f, r, state, post)
    return art, ModelSpec.from_dict(name, {"artifact": str(art)}, str(tmp_path))

def _mi(pairs):
    return pd.MultiIndex.from_tuples(pairs, names=["trade_date", "symbol"])

def _tr(d, side, trig, price, shares, net=None, sym="X"):
    return (d, sym, side, trig, price, shares) + (() if net is None else (net,))

def _dummy_cls():
    class S(Strategy):
        def on_start(self, provider, first_date, end_date=None): pass
        def select(self, bars, snapshot, provider): return {"buy": [], "sell": []}
        def calc_conditions(self, symbol, entry_price, bar, holding_days): return []
    return S

def _assert_scaler_ref(x):
    rx = np.where(np.isinf(x), np.nan, x)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        rm, rs = np.nanmean(rx, axis=0), np.nanstd(rx, axis=0)
    rm = np.where(np.isnan(rm), 0.0, rm)
    rs = np.where(np.isnan(rs) | (rs < 1e-10), 1.0, rs)
    mean, std = trainer._fit_scaler(x)
    np.testing.assert_allclose(mean, rm, rtol=1e-12)
    np.testing.assert_allclose(std, rs, rtol=1e-12)
    return mean, std

@pytest.mark.parametrize("cfg,data,meta,req,expected", [
    ({"artifact": "a.onnx"}, b"x", {}, True, ("panel", "ml_a", "xs_rank")),
    ({"artifact": "a.onnx"}, b"x", {"state_features": ["hold_days"], "post_transform": "none"},
     True, ("holding", "ml_a", "none")),
    ({"artifact": "a.onnx", "role": "exit_guard"}, b"x", {}, True, ("panel", "ml_a", "xs_rank")),
    ({"artifact": "a.onnx"}, b"trained-onnx-bytes",
     {"artifact_sha256": hashlib.sha256(b"trained-onnx-bytes").hexdigest()},
     True, ("panel", "ml_a", "xs_rank")),
], ids=["panel_ok", "holding_derived", "role_ignored", "sha256_ok"])
def test_model_spec_valid(tmp_path, cfg, data, meta, req, expected):
    _write_art(tmp_path, data=data, meta=meta)
    s = ModelSpec.from_dict("a", cfg, str(tmp_path), require_meta=req)
    assert (s.scope, s.column, s.post_transform) == expected
    if "artifact_sha256" in meta:
        assert s.meta["artifact_sha256"] == meta["artifact_sha256"]
    elif expected[0] == "panel":
        assert s.feature_order == ["mom20", "turnover_rate"]

@pytest.mark.parametrize("feats,sha_meta", [
    ({"factors": ["mom20"], "raw": [], "state": ["hold_days"]}, None),
    ({"factors": ["mom20"], "raw": ["turnover_rate"]}, "0" * 64),
], ids=["bootstrap_inline", "bootstrap_skip_sha"])
def test_model_spec_bootstrap(tmp_path, feats, sha_meta):
    if sha_meta:
        write_meta(tmp_path / "a.meta.json", artifact_sha256=sha_meta)
    cfg = {"artifact": "a.onnx", "features": feats}
    s = ModelSpec.from_dict("a", cfg, str(tmp_path), require_meta=False)
    assert s.artifact == str(tmp_path / "a.onnx") and not (tmp_path / "a.onnx").exists()
    if "state" in feats:
        assert s.scope == "holding" and s.state_features == ["hold_days"]

@pytest.mark.parametrize("cfg,req,art,wm,meta,match", [
    ({"artifact": "nope.onnx"}, True, False, False, {}, "artifact 不存在"),
    ({"artifact": "a.onnx"}, True, True, False, {}, "缺少 meta"),
    ({"artifact": "nope.onnx"}, False, False, False, {}, "artifact 不存在"),
    ({"artifact": "nope.onnx", "features": {"factors": ["mom20"]}},
     True, False, False, {}, "artifact 不存在"),
    ({"artifact": "nope.txt", "features": {"factors": ["mom20"]}},
     False, False, False, {}, "必须是 .onnx"),
    ({"artifact": "a.onnx"}, True, True, True, {"version": 1}, "meta 版本"),
    ({"artifact": "a.onnx"}, True, True, True, {"version": 2}, "需要 version=3"),
    ({"artifact": "a.onnx"}, True, True, True, {"scaler_mean": [0., 0., 0.]}, "scaler_mean 维度"),
    ({"artifact": "a.onnx", "features": {"factors": ["vol_z"], "raw": []}},
     True, True, True, {}, "不一致"),
    ({"artifact": "a.onnx"}, True, True, True,
     {"state_features": ["magic"]}, "不支持的 state_features"),
    ({"artifact": "a.onnx"}, True, True, True, {"post_transform": "magic"}, "post_transform"),
])
def test_model_spec_errors(tmp_path, cfg, req, art, wm, meta, match):
    if art:
        _write_art(tmp_path, meta=meta, write_m=wm)
    with pytest.raises(ValueError, match=match):
        ModelSpec.from_dict("a", cfg, str(tmp_path), require_meta=req)

def test_model_spec_sha256_mismatch(tmp_path):
    good = hashlib.sha256(b"original-bytes").hexdigest()
    bad = hashlib.sha256(b"tampered-bytes").hexdigest()
    _write_art(tmp_path, data=b"tampered-bytes", meta={"artifact_sha256": good})
    with pytest.raises(ValueError, match="artifact_sha256") as ei:
        ModelSpec.from_dict("a", {"artifact": "a.onnx"}, str(tmp_path))
    assert good[:12] in str(ei.value) and bad[:12] in str(ei.value)

def _loader_models(tmp_path, state=(), post="xs_rank"):
    art = _write_art(tmp_path, "m.onnx", meta={"state_features": list(state),
                                               "post_transform": post})
    return {"m": {"artifact": str(art)}}

def test_loader_model_features_join_closure(tmp_path):
    s = build_strategy(_dummy_cls(), {}, factor_specs=[{"factor": "ml_m", "weight": 0.5}],
                       models=_loader_models(tmp_path))
    names = {x["name"]: x for x in s.FACTOR_SPECS}
    assert not names["ml_m"]["materialize_only"] and names["mom20"]["materialize_only"]
    assert "mom20" in s.FACTOR_NODES and "turnover_rate" in s.REQUIRED_FIELDS
    assert s.config["models_meta"][0]["name"] == "m"
    assert s.config["models_meta"][0]["scope"] == "panel"

@pytest.mark.parametrize("cfg,specs,state,post,match", [
    ({}, [{"factor": "ml_ghost"}], None, "xs_rank", "未声明的模型列"),
    ({}, [{"factor": "ml_m"}], ("hold_days",), "none", "holding scope"),
    ({"conditions": {"model_exit": [{"model": "ghost", "threshold": 0.5}]}},
     None, (), "xs_rank", "未声明的模型"),
])
def test_loader_rejects_invalid_model_refs(tmp_path, cfg, specs, state, post, match):
    models = None if state is None else _loader_models(tmp_path, state, post)
    with pytest.raises(ValueError, match=match):
        build_strategy(_dummy_cls(), cfg, factor_specs=specs, models=models)

def test_loader_model_exit_shape_and_warn(tmp_path, caplog):
    for bad, msg in (({"model": "m"}, "model_exit 必须是 list"),
                     ([{"model": "m", "threshold": 2}], "threshold")):
        with pytest.raises(ValueError, match=msg):
            _validate_conditions({"model_exit": bad})
    assert _validate_conditions({"model_exit": [{"model": "m", "threshold": 0.6}]})[
        "model_exit"
    ][0]["model"] == "m"
    models = _loader_models(tmp_path, ("hold_days",), "xs_rank")
    with caplog.at_level(logging.WARNING, logger="btcore.strategy_loader"):
        build_strategy(_dummy_cls(), {"conditions": {"model_exit": [{"model": "m",
                       "threshold": 0.6}]}}, models=models)
    assert any("post_transform" in r.message for r in caplog.records)

def test_guard_trading_day_hold_days():
    idx = _mi([(d, "A") for d in ("20240605", "20240606", "20240607", "20240610")])
    panel = pd.DataFrame({"mom20": [1.0, np.nan, 3.0, 4.0], "turnover_rate": 0.5}, index=idx)
    pairs = pd.DataFrame([{"symbol": "A", "buy_date": "20240605", "sell_date": "20240610",
                           "buy_price": 10.0, "pnl": -1.0, "trigger": "TREND_BREAK",
                           "holding_days": 5}])
    spec = make_spec(features=["mom20"], raw_features=["turnover_rate"],
                     state_features=["hold_days"])
    s = labels.build_guard_samples(panel, pairs, spec, lookahead=2)
    assert s["hold_days"].tolist() == [1.0, 2.0, 3.0, 4.0]
    assert s["label"].tolist() == [0, 1, 1, 0] and np.isnan(s["mom20"].iloc[1])

@pytest.mark.parametrize("x,exp_mean", [
    (np.array([[1.0, np.nan], [3.0, 2.0], [5.0, 4.0]]), (3.0, 3.0)),
    (np.array([[1.0, np.inf], [3.0, 2.0], [5.0, np.nan]]), (3.0, 2.0)),
], ids=["nan_aware", "inf_robust"])
def test_fit_scaler_robust(x, exp_mean):
    mean, std = _assert_scaler_ref(x)
    assert np.isfinite(mean).all() and np.isfinite(std).all()
    assert tuple(mean) == pytest.approx(exp_mean)
    if np.isnan(x[0, 1]):
        sc = trainer._scale(x, mean, std)
        assert sc[0, 1] == 0.0 and sc[0, 0] == pytest.approx((1.0 - 3.0) / std[0])
        m2, s2 = trainer._fit_scaler(np.full((3, 1), np.nan))
        assert (m2[0], s2[0]) == (0.0, 1.0)

def test_pit_training_domain():
    idx = _mi([(d, s) for d in ("20240603", "20240604", "20240605") for s in "ABC"])
    panel = pd.DataFrame({"mom20": 1.0}, index=idx)
    out = dataset.apply_pit_membership(panel, {"20240603": {"A", "B"},
                                               "20240605": {"A", "B", "C"}})
    assert set(out.loc["20240603"].index) == set(out.loc["20240604"].index) == {"A", "B"}
    assert set(out.loc["20240605"].index) == {"A", "B", "C"}
    assert len(dataset.apply_pit_membership(panel, None)) == len(panel)

def _multi_db(tmp_path, statuses, trades):
    path = tmp_path / "multi.db"
    conn = database.init_backtest_db(str(path))
    ids = [_write_run(conn, s) for s in statuses]
    for row in trades:
        _insert_trade(conn, ids[row[0]], row[1:])
    conn.commit()
    conn.close()
    return str(path), ids

@pytest.mark.parametrize("rows,buy_p,pnl,trig,dates", [
    ([_tr("20240102", "BUY", "TARGET", 10, 100), _tr("20240110", "SELL", "TREND_BREAK", 9, 100)],
     10.0, -100.0, "TREND_BREAK", ("20240102", "20240110")),
    ([_tr("20240102", "BUY", "BREAKOUT_BUY", 10, 100),
      _tr("20240110", "SELL", "TREND_BREAK", 9, 100)],
     10.0, -100.0, "TREND_BREAK", ("20240102", "20240110")),
    ([_tr("20240102", "BUY", "MANUAL", 10, 100), _tr("20240105", "STK_DIV", "CORPORATE", 0, 140),
      _tr("20240108", "SELL", "MANUAL", 5.1, 140)],
     1000 / 140, 140 * 5.1 - 1000, "MANUAL", ("20240102", "20240108")),
    ([_tr("20240102", "BUY", "MANUAL", 10, 1000), _tr("20240105", "SELL", "MANUAL", 9, 500),
      _tr("20240110", "SELL", "TREND_BREAK", 8, 500)],
     10.0, -1500.0, "TREND_BREAK", ("20240102", "20240110")),
    ([_tr("20240102", "BUY", "MANUAL", 10, 100), _tr("20240103", "BUY", "MANUAL", 12, 100),
      _tr("20240110", "SELL", "MANUAL", 11, 200)],
     11.0, 0.0, "MANUAL", ("20240102", "20240110")),
    ([_tr("20240102", "BUY", "MANUAL", 10, 100), _tr("20240110", "SELL", "TREND_BREAK", 9, 100),
      _tr("20240110", "DIV", "CORPORATE", 0, 0, 50.0)],
     10.0, -50.0, "TREND_BREAK", ("20240102", "20240110")),
    ([_tr("20240102", "BUY", "MANUAL", 10, 100), _tr("20240110", "SELL", "TREND_BREAK", 7, 140),
      _tr("20240110", "STK_DIV", "CORPORATE", 0, 140)],
     1000 / 140, 7 * 140 - 1000, "TREND_BREAK", ("20240102", "20240110")),
    ([_tr("20240102", "BUY", "MANUAL", 10, 100),
      _tr("20240105", "ADJUST", "MANUAL", 0, 0, -500, ""),
      _tr("20240110", "SELL", "TREND_BREAK", 9, 100)],
     10.0, -100.0, "TREND_BREAK", ("20240102", "20240110")),
], ids=["target", "cond", "stk_div", "partial", "pyramid", "same_div", "same_stk_div", "adjust"])
def test_trade_pair_valid_rounds(tmp_path, caplog, rows, buy_p, pnl, trig, dates):
    with caplog.at_level(logging.WARNING, logger="btcore.ml.labels"):
        pairs = labels.extract_trade_pairs(_db(tmp_path, rows))
    r = pairs.iloc[0]
    assert len(pairs) == 1 and not caplog.records and r["trigger"] == trig
    assert r["buy_price"] == pytest.approx(buy_p, abs=1e-4) and r["pnl"] == pytest.approx(pnl)
    assert (r["buy_date"], r["sell_date"]) == dates

@pytest.mark.parametrize("rows,warn", [
    ([_tr("20240102", "SELL", "MANUAL", 9, 100)], "卖出无对应买入"),
    ([_tr("20240102", "BUY", "MANUAL", 10, 100), _tr("20240110", "SELL", "MANUAL", 9, 150)],
     "卖出股数超过买入"),
], ids=["dangling_sell", "oversell"])
def test_trade_pair_invalid_warns(tmp_path, caplog, rows, warn):
    with caplog.at_level(logging.WARNING, logger="btcore.ml.labels"):
        pairs = labels.extract_trade_pairs(_db(tmp_path, rows))
    assert len(pairs) == 0 and any(warn in r.message for r in caplog.records)

def test_trade_pair_multi_run_and_missing_runs(tmp_path, caplog):
    db, ids = _multi_db(tmp_path, ["completed", "completed"], [
        (0, *_tr("20240102", "BUY", "MANUAL", 10, 100)),
        (1, *_tr("20240103", "BUY", "MANUAL", 20, 100)),
        (0, *_tr("20240110", "SELL", "TREND_BREAK", 9, 100)),
        (1, *_tr("20240111", "SELL", "MANUAL", 22, 100)),
    ])
    p0, p1 = labels.extract_trade_pairs(db, ids[0]), labels.extract_trade_pairs(db, ids[1])
    assert len(p0) == 1 and p0.iloc[0]["buy_price"] == pytest.approx(10.0)
    assert p0.iloc[0]["pnl"] == -100.0 and len(p1) == 1 and p1.iloc[0]["pnl"] == 200.0
    db2, ids2 = _multi_db(tmp_path, ["completed", "running"], [
        (0, *_tr("20240102", "BUY", "MANUAL", 10, 100)),
        (0, *_tr("20240110", "SELL", "MANUAL", 11, 100)),
        (1, *_tr("20240102", "BUY", "MANUAL", 5, 100, sym="Y")),
    ])
    with caplog.at_level(logging.WARNING, logger="btcore.ml.labels"):
        pairs = labels.extract_trade_pairs(db2)
    assert len(pairs) == 1 and pairs.iloc[0]["symbol"] == "X"
    assert any(f"run_id={ids2[0]}" in r.message for r in caplog.records)
    legacy = tmp_path / "legacy.duckdb"
    c = duckdb.connect(str(legacy))
    c.execute("CREATE TABLE trade_log (id BIGINT, date VARCHAR, symbol VARCHAR, side VARCHAR,"
              " trigger VARCHAR, price DOUBLE, shares BIGINT, net_amount DOUBLE)")
    c.close()
    with pytest.raises(ValueError, match="runs"):
        labels.extract_trade_pairs(str(legacy))

def _clone_guard(tmp_path, src_art):
    art2 = tmp_path / "g2.onnx"
    art2.write_bytes(src_art.read_bytes())
    write_meta(tmp_path / "g2.meta.json", name="g2",
               features={"factors": ["mom20"], "raw": ["turnover_rate", "pe_ttm"]},
               state_features=["hold_days"], post_transform="none",
               scaler_mean=[0.0] * 4, scaler_std=[1.0] * 4)
    return ModelSpec.from_dict("g2", {"artifact": str(art2)}, str(tmp_path))

def test_runtime_panel_materialize_and_guards(tmp_path):
    _, spec = _load_model(tmp_path, post="xs_rank")
    idx = _mi([("20240603", "A"), ("20240603", "B"), ("20240604", "A"), ("20240604", "B")])
    df = pd.DataFrame({"mom20": [1.0, 2.0, 3.0, 4.0], "turnover_rate": 1.0}, index=idx)
    ml_runtime.materialize_predictions(df, [spec])
    assert df.loc[("20240603", "B"), "ml_m"] > df.loc[("20240603", "A"), "ml_m"]
    assert 0.0 < df["ml_m"].min() <= df["ml_m"].max() <= 1.0
    with pytest.raises(ValueError, match="特征列未物化"):
        ml_runtime.materialize_predictions(
            pd.DataFrame({"mom20": [1.0]}, index=_mi([("20240603", "A")])), [spec]
        )
    df_m = pd.DataFrame({"mom20": [1.0, 1.0, np.nan], "turnover_rate": [1.0, np.nan, np.nan]},
                        index=_mi([("20240603", s) for s in ("FULL", "HALF", "NONE")]))
    ml_runtime.materialize_predictions(df_m, [spec])
    assert not np.isnan(df_m.loc[("20240603", "FULL"), "ml_m"])
    assert not np.isnan(df_m.loc[("20240603", "HALF"), "ml_m"])
    assert np.isnan(df_m.loc[("20240603", "NONE"), "ml_m"])

def test_runtime_holding_single_and_batch(tmp_path):
    art, spec = _load_model(tmp_path, "g", 4, ("hold_days", "ret_from_entry"))
    spec2 = _clone_guard(tmp_path, art)
    bars = [make_bar(close=11.0, close_hfq=11.0, mom20=1.0, turnover_rate=1.0),
            make_bar(close=10.5, close_hfq=10.5, mom20=0.5, turnover_rate=0.8)]
    holds = [make_holding(entry_price=10.0, holding_days=5),
             make_holding(entry_price=9.0, holding_days=2)]
    s0 = ml_runtime.holding_score(spec, bars[0], holds[0])
    assert s0 is not None and 0.0 <= s0 <= 1.0
    assert ml_runtime.holding_score(spec2, {"trade_date": "20240603"}, holds[0]) is None
    assert ml_runtime.holding_score(spec, {"trade_date": "20240603"}, holds[0]) is not None
    for a, b in zip(ml_runtime.holding_scores_batch(spec, bars, holds),
                    [ml_runtime.holding_score(spec, b, h) for b, h in zip(bars, holds)]):
        assert (a is None and b is None) or a == pytest.approx(b, abs=1e-9)
    assert ml_runtime.holding_scores_batch(spec2, [{"trade_date": "20240603"}], holds[:1]) == [None]

@pytest.mark.parametrize("bar,exp", [
    (make_bar(close=10.0, close_hfq=30.0), 0.0), (make_bar(close=10.0, close_hfq=28.5), 0.0),
    ({"close": 10.0}, 0.0), (make_bar(close=12.0, close_hfq=36.0), 0.2),
])
def test_runtime_state_features_raw_price_basis(bar, exp):
    st = ml_runtime.compute_state_features(
        ["hold_days", "ret_from_entry"], bar, make_holding(entry_price=10.0, holding_days=7)
    )
    assert st["hold_days"] == 7.0 and st["ret_from_entry"] == pytest.approx(exp)

def test_runtime_inf_neutral_and_flat_transform(tmp_path):
    art, spec = _load_model(tmp_path)
    assert np.isfinite(ml_runtime._run_batch(spec, np.array([[np.inf, -np.inf]]))).all()
    write_meta(tmp_path / "m.meta.json", scaler_mean=[3.0, 1.0], scaler_std=[2.0, 1.0])
    spec2 = ModelSpec.from_dict("m", {"artifact": str(art)}, str(tmp_path))
    assert float(ml_runtime._run_batch(spec2, np.array([[np.nan, np.nan]]))[0]) == pytest.approx(
        float(ml_runtime._run_batch(spec2, np.array([[3.0, 1.0]]))[0])
    )
    s = pd.Series({"A": 1.0, "B": 3.0, "C": 2.0})
    r = ml_runtime.apply_post_transform_flat(s, "xs_rank")
    assert r["B"] == 1.0 and r["A"] == pytest.approx(1 / 3)
    z = ml_runtime.apply_post_transform_flat(s, "xs_zscore")
    assert z.mean() == pytest.approx(0.0, abs=1e-9)

def _panel_eng(tmp_path, art, db_name):
    strat = build_strategy(MlTopKStrategy, {"initial_capital": 1_000_000, "max_positions": 3},
                           factor_specs=[{"factor": "ml_m", "weight": 1.0}],
                           models={"m": {"artifact": str(art)}})
    return Engine(strat, DataProvider(MockDataBackend()), db_path=str(tmp_path / db_name))

def _hold_strat(tmp_path, threshold=0.01):
    art = _make_model(tmp_path, "g", ["mom20"], ["turnover_rate"], ("hold_days", "ret_from_entry"))

    class HoldAll(Strategy):
        def on_start(self, provider, first_date, end_date=None):
            self._cb = ConditionBuilder(self.config.get("conditions"))
        def select(self, bars, snapshot, provider):
            return {"buy": [] if snapshot.holdings else [bars_to_df(bars).index[0]], "sell": []}
        def calc_conditions(self, symbol, entry_price, bar, holding_days):
            return self._cb.calc(symbol, entry_price, bar, holding_days)

    cfg = {"initial_capital": 1_000_000, "max_positions": 3,
           "conditions": {"model_exit": [{"model": "g", "threshold": threshold}]}}
    return build_strategy(HoldAll, cfg, models={"g": {"artifact": str(art)}})

def test_engine_panel_scoring_and_window_warn(tmp_path, caplog):
    art = _make_model(tmp_path, post="xs_rank")
    with caplog.at_level(logging.WARNING, logger="btcore.engine"):
        eng = _panel_eng(tmp_path, art, "r.db")
        eng.run("20240603", "20240614")
    db = str(tmp_path / "r.db")
    assert eng.bars_df["ml_m"].between(0, 1, inclusive="both").all()
    assert _query(db, "SELECT COUNT(*) FROM ml_predictions")[0][0] > 0
    assert {r[0] for r in _query(db, "SELECT DISTINCT model FROM ml_predictions")} == {"m"}
    assert any("样本内乐观偏差" in r.message for r in caplog.records)
    caplog.clear()
    write_meta(tmp_path / "m.meta.json", train_window=["20230101", "20231231"],
               artifact_sha256=hashlib.sha256(art.read_bytes()).hexdigest())
    with caplog.at_level(logging.WARNING, logger="btcore.engine"):
        _panel_eng(tmp_path, art, "w2.db").run("20240603", "20240614")
    assert not any("样本内乐观偏差" in r.message for r in caplog.records)

def test_engine_holding_model_exit_and_t1(tmp_path):
    db = str(tmp_path / "g.db")
    Engine(_hold_strat(tmp_path), DataProvider(MockDataBackend()), db_path=db).run(
        "20240603", "20240614"
    )
    exits = _query(db, "SELECT date, symbol, price FROM trade_log WHERE trigger='ML_EXIT'")
    assert exits and _query(db, "SELECT COUNT(*) FROM ml_predictions WHERE model='g'")[0][0] > 0
    assert all(p > 0 for _, _, p in exits)
    buys: dict[str, list[str]] = {}
    for d, s in _query(db, "SELECT date, symbol FROM trade_log WHERE side='BUY' ORDER BY date"):
        buys.setdefault(s, []).append(d)
    for d, s, _ in exits:
        assert all(d > bd for bd in buys.get(s, []) if bd <= d), (s, d)

def test_training_build_panel_unknown_level_warns(monkeypatch, caplog):
    monkeypatch.setattr(dataset.factor_plan, "validate_materialization",
                        lambda *a, **k: [{"level": "fatal", "message": "合成未知级别"}])
    spec = ModelSpec(name="p", artifact="x.onnx", features=["mom20"])
    with caplog.at_level(logging.WARNING, logger="btcore.ml.dataset"):
        panel = dataset.build_panel(MockDataBackend(), None, "20240603", "20240614",
                                    spec, load_library(), benchmark="000300.SH")
    msgs = [r.message for r in caplog.records]
    assert len(panel) > 0 and any("未知 issue level" in m for m in msgs)
    assert any("合成未知级别" in m for m in msgs)

def test_training_dataset_matches_engine_panel(tmp_path):
    art = _make_model(tmp_path)
    strat = build_strategy(MlTopKStrategy, {"initial_capital": 1_000_000},
                           factor_specs=[{"factor": "ml_m"}], models={"m": {"artifact": str(art)}})
    eng = Engine(strat, DataProvider(MockDataBackend()), db_path=str(tmp_path / "c.db"))
    eng.run("20240603", "20240614")
    ds = dataset.build_panel(MockDataBackend(), None, "20240603", "20240614",
                             strat.MODEL_SPECS[0], load_library(), benchmark="000300.SH")
    common = eng.bars_df.index.intersection(ds.index)
    assert len(common) > 0
    for col in ("mom20", "turnover_rate", "close_hfq"):
        a, b = eng.bars_df.loc[common, col], ds.loc[common, col]
        assert (((a - b).abs().fillna(0) < 1e-9) | (a.isna() & b.isna())).all(), col

def test_training_guard_samples_match_engine_holding_days(tmp_path):
    class BuyThenSell(Strategy):
        def on_start(self, provider, first_date, end_date=None): pass
        def calc_conditions(self, symbol, entry_price, bar, holding_days): return []
        def select(self, bars, snapshot, provider):
            if not snapshot.holdings:
                if getattr(self, "_bought", False):
                    return {"buy": [], "sell": []}
                self._bought = True
                return {"buy": [sorted(bars)[0]], "sell": []}
            sym = next(iter(snapshot.holdings))
            return {"buy": [], "sell": [sym] if snapshot.holdings[sym].holding_days >= 6 else []}

    db = str(tmp_path / "hd.db")
    Engine(build_strategy(BuyThenSell, {"initial_capital": 1_000_000, "max_positions": 3}),
           DataProvider(MockDataBackend()), db_path=db, debug=True).run("20240603", "20240614")
    pairs = labels.extract_trade_pairs(db)
    sym = pairs.iloc[0]["symbol"]
    spec = ModelSpec(name="g", artifact="x.onnx", features=["mom20"],
                     raw_features=["turnover_rate"], state_features=["hold_days"])
    panel = dataset.build_panel(MockDataBackend(), [sym], "20240603", "20240614",
                                spec, load_library(), benchmark="000300.SH")
    samples = labels.build_guard_samples(panel, pairs, spec, lookahead=0)
    snaps = {d: h["holding_days"]
             for d, js in _query(db, "SELECT date, snapshot_json FROM debug_snapshots")
             if (h := json.loads(js)["holdings_detail"].get(sym))}
    assert len(pairs) == 1 and len(samples) >= 5 and samples["hold_days"].max() >= 5
    for row in samples.itertuples():
        assert row.hold_days == snaps[row.trade_date], row.trade_date

def test_training_split_metrics_and_labels():
    dates = pd.Series([f"202401{d:02d}" for d in range(1, 21)] * 3)
    tr, te = trainer.time_split_masks(dates, horizon=3)
    tr_d, te_d, uniq = set(dates[tr]), set(dates[te]), sorted(dates.unique())
    b = uniq.index(min(te_d))
    assert not (tr_d & te_d) and not (set(uniq[max(0, b - 3):b]) & tr_d)
    idx = _mi([(d, s) for d in ("20240101", "20240102", "20240103") for s in "ABCDEFGHIJ"])
    ic = metrics.daily_rank_ic(pd.Series(np.tile(range(1, 11), 3), index=idx, dtype=float),
                               pd.Series(np.tile(np.arange(0.01, 0.11, 0.01), 3), index=idx))
    s = metrics.summarize_ic(ic)
    lay = metrics.layered_returns(pd.Series(np.tile(range(1, 11), 3), index=idx, dtype=float),
                                  pd.Series(np.tile(np.arange(0.01, 0.11, 0.01), 3), index=idx), 5)
    assert (ic > 0.9999).all() and s["ic_mean"] == pytest.approx(1.0) and s["n_days"] == 3
    assert lay["monotonic"] and lay["long_short"] == pytest.approx(0.08)
    lidx = _mi([(d, s) for d in ("d1", "d2", "d3", "d4") for s in "AB"])
    lab = labels.xs_forward_return(
        pd.DataFrame({"close_hfq": [10, 20, 11, 22, 12.1, 26.4, 13.31, 29.04]}, index=lidx), 1
    )
    assert np.isnan(lab.loc[("d4", "A"), "label"])
    assert lab.loc[("d2", "B"), "label"] > lab.loc[("d2", "A"), "label"]

def test_write_ml_predictions_skips_none_scores(tmp_path):
    db = str(tmp_path / "ml.db")
    conn = database.init_backtest_db(db)
    rid = _write_run(conn)
    database.write_ml_predictions(conn, rid, "20240102",
                                  [("m", "A", None), ("m", "B", float("nan")), ("m", "C", 0.5)])
    conn.close()
    rows = _query(db, f"SELECT symbol, score FROM ml_predictions WHERE run_id={rid}")
    assert rows == [("C", 0.5)]
