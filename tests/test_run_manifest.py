"""运行清单覆盖回测有效身份，并保留旧 runs.config_json 读取方式。"""

import json
from types import SimpleNamespace

import duckdb
import numpy as np
import pytest

from btcore import database, run_manifest
from btcore.engine import Engine
from btcore.provider import DataProvider
from btcore.run_manifest import build_run_manifest, serialize_run_config
from btcore.strategy import Strategy
from research.report import load_runs
from tests.conftest import MockDataBackend


class ManifestStrategy(Strategy):
    def select(self, bars, snapshot, provider):
        return {}

    def calc_conditions(self, symbol, entry_price, bar, holding_days):
        return []


def _strat(weight=1.0, expr="close_hfq / pre_close", min_price=5):
    s = ManifestStrategy(config={"initial_capital": 100_000, "custom": "value"},
                         factor_specs=[{"name": "momentum", "weight": weight, "ascending": False}],
                         filter_rules={"min_price": min_price})
    s.FACTOR_NODES = {"momentum": {"expr": expr}}
    return s


def _manifest(s, cap=100_000, mp=20, bm=None, backend=None):
    return build_run_manifest(s, initial_capital=cap, max_positions=mp, benchmark=bm,
                              backend=object() if backend is None else backend)


def _ser(s, cap=100_000, mp=20, bm=None, backend=None, **kw):
    return serialize_run_config(s, cap, mp, bm, object() if backend is None else backend, **kw)


def test_manifest_weights_closure_and_hashes(tmp_path):
    c1 = json.loads(_ser(_strat(1), 200_000, 7, "000300.SH"))
    c2 = json.loads(_ser(_strat(2), 200_000, 7, "000300.SH"))
    assert json.dumps(_strat(1).config, sort_keys=True) == json.dumps(
        _strat(2).config, sort_keys=True)
    assert (c1["initial_capital"], c1["max_positions"]) == (200_000, 7)
    assert c1["_run_manifest"]["factor_specs"] != c2["_run_manifest"]["factor_specs"]
    assert c1["_run_manifest"]["factor_nodes"] == c2["_run_manifest"]["factor_nodes"]
    db = str(tmp_path / "runs.duckdb")
    for w in (1, 2):
        Engine(_strat(w), DataProvider(MockDataBackend()), db_path=db).run("20240603", "20240607")
    with duckdb.connect(db, read_only=True) as c:
        rows = c.execute("SELECT config_json FROM runs ORDER BY run_id").fetchall()
    assert [json.loads(r[0])["_run_manifest"]["factor_specs"][0]["weight"] for r in rows] == [1, 2]
    s = _strat()
    eng = Engine(s, DataProvider(MockDataBackend()), initial_capital=200_000, max_positions=7)
    s.config["slippage_ticks"] = 9
    eff = json.loads(_ser(s, eng.initial_capital, eng.max_positions, eng.benchmark,
                          eng.provider.backend, effective_config=eng._run_effective_config))[
        "_run_manifest"]["effective_config"]
    assert (eff["slippage_ticks"], eff["commission_rate"],
            eff["initial_capital"], eff["max_positions"]) == (2, 0.00015, 200_000, 7)
    s3 = _strat(min_price=8, expr="close_hfq / pre_close + 1")
    s3.config.update(commission_rate=0.002, slippage_ticks=5)
    m = _manifest(s3, 200_000, 7, "000300.SH")
    assert m["filter_rules"]["min_price"] == 8 and m["factor_nodes"]["momentum"]["expr"].endswith(
        "+ 1")
    assert all(m["effective_config"][k] == v for k, v in (
        ("initial_capital", 200_000), ("benchmark", "000300.SH"),
        ("execution_price", "open"), ("commission_rate", 0.002), ("slippage_ticks", 5)))
    assert m["data_source"]["identity_strength"] == "unknown"
    base = _manifest(_strat())["manifest_sha256"]
    assert base != _manifest(_strat(min_price=6))["manifest_sha256"]
    assert base != _manifest(_strat(expr="close_hfq / pre_close + 1"))["manifest_sha256"]


def test_manifest_model_artifact_and_data_sources(tmp_path):
    (art := tmp_path / "model.onnx").write_bytes(b"model-content")
    s = _strat()
    s.MODEL_SPECS = [SimpleNamespace(
        name="alpha", artifact=str(art), scope="panel", features=["momentum"],
        raw_features=["turnover_rate"], state_features=[], post_transform="xs_rank",
        scaler_mean=[0.2, 0.3], scaler_std=[1.0, 2.0],
        meta={"features": {"factors": ["momentum"]}, "version": 3})]
    mdl = _manifest(s)["models"][0]
    assert mdl["artifact"]["sha256"] and mdl["meta"]["version"] == 3
    assert mdl["post_transform"] == "xs_rank"
    (mdb := tmp_path / "market.duckdb").write_bytes(b"market-snapshot")
    s.config["numpy_value"] = np.int64(4)
    b1 = SimpleNamespace(db_path=str(mdb), snapshot_id="snap-7")
    assert (raw := _ser(s, backend=b1)) == _ser(s, backend=b1)
    ds1 = json.loads(raw)["_run_manifest"]["data_source"]
    assert (ds1["snapshot_id"], ds1["identity_strength"]) == ("snap-7", "provider_snapshot")
    b2 = SimpleNamespace(db_path=str(mdb), snapshot_id="")
    ds2 = _manifest(_strat(), backend=b2)["data_source"]
    assert ds2["source"]["size_bytes"] == len(b"market-snapshot")
    assert ds2["source"]["mtime_ns"] is not None
    assert (ds2["identity_strength"], ds2["snapshot_id"]) == ("unknown", "")


def test_manifest_errors_missing_git_and_legacy_read(tmp_path, monkeypatch):
    s = _strat()
    s.config["bad"] = object()
    with pytest.raises(ValueError, match="不支持的值类型"):
        _ser(s)
    s.config.pop("bad")
    s.config["_run_manifest"] = {}
    with pytest.raises(ValueError, match="保留键冲突"):
        _ser(s)
    monkeypatch.setattr(run_manifest.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("git unavailable")))
    assert _manifest(_strat())["code"]["git_commit"] is None
    db, old_cfg = str(tmp_path / "legacy.duckdb"), {"initial_capital": 100_000,
                                                    "max_positions": 5, "custom": "x"}
    with database.init_backtest_db(db) as c:
        database.write_run(c, created_at="2026-01-01T00:00:00", strategy="Legacy",
                           start_date="20260101", end_date="20260102", initial_capital=100_000,
                           config_json=json.dumps(old_cfg), status="completed")
    assert json.loads(load_runs(db, [1])[0]["meta"]["config_json"]) == old_cfg
