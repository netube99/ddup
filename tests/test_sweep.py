"""sweep 工具函数测试。"""

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from btcore import database
from research.sweep import expand_params, nested_set


def _write_sweep(tmp_path, params, base_text="top_k: 5\n"):
    (base := tmp_path / "base.yaml").write_text(base_text)
    (cfg := tmp_path / "sweep.yaml").write_text(yaml.dump({"base": str(base), "params": params}))
    return cfg


def _patch_run(monkeypatch, cfg, out_db, handler):
    import scripts.sweep as sweep_mod

    monkeypatch.setattr(sweep_mod.subprocess, "run", handler)
    monkeypatch.setattr(sys, "argv", ["sweep.py", str(cfg), "--start", "20240101",
                                      "--end", "20240131", "--out", str(out_db)])
    return sweep_mod.main()


def _fake_ok(cmd, stats=None, seen=None):
    if seen is not None:
        seen.append(cmd)
    with database.init_backtest_db(cmd[cmd.index("--out") + 1]) as conn:
        rid = database.write_run(conn, created_at="2026", strategy="demo", start_date="20240101",
                                 end_date="20240131", initial_capital=100000, config_json="{}",
                                 status="completed")
        database.write_run_stats(conn, rid, stats or {})
    return subprocess.CompletedProcess(cmd, 0, "", "")


@pytest.mark.parametrize("target,path,val,expected", [
    ({"a": {"b": 1}}, "a.b", 42, {"a": {"b": 42}}),
    ({"a": {}}, "a.b.c", "hello", {"a": {"b": {"c": "hello"}}}),
    ({"x": 1}, "y", 2, {"x": 1, "y": 2}),
    ({"config": {}}, "config.threshold", 0.03, {"config": {"threshold": 0.03}}),
], ids=["existing", "new", "top_level", "float"])
def test_nested_set(target, path, val, expected):
    nested_set(target, path, val)
    assert target == expected


def test_expand_params_and_validation():
    assert [r[0] for r in expand_params({"top_k": [5, 10]})] == ["top_k=5", "top_k=10"]
    assert [r[0] for r in expand_params({"top_k": [5], "threshold": [0.02, 0.03]})] == [
        "top_k=5, threshold=0.02", "top_k=5, threshold=0.03"]
    assert [r[0] for r in expand_params({"config.max_positions": [10, 20]})] == [
        "max_positions=10", "max_positions=20"]
    [(lbl, d)] = expand_params({"top_k": [3], "config.max_positions": [5]})
    assert d == {"top_k": 3, "config.max_positions": 5} and "top_k=3" in lbl
    for bad in ({"config.top_k": 3}, {"config.benchmark": "000300.SH"}):
        with pytest.raises(ValueError, match="候选值必须是列表"):
            expand_params(bad)


@pytest.mark.parametrize("params,rc,stream,checks", [
    ({"config.top_k": 3}, 2, "stderr", ("候选值必须是列表",)),
    ({}, 2, "stderr", ("params",)),
    ({"top_k": [5, 10]}, 0, "stdout", ("参数组合数: 2", "top_k=5", "top_k=10")),
], ids=["scalar_exit_2", "empty_exit_2", "dry_run_ok"])
def test_cli_dry_run(tmp_path, params, rc, stream, checks):
    r = subprocess.run([sys.executable, "scripts/sweep.py", str(_write_sweep(tmp_path, params)),
                        "--start", "20240101", "--end", "20240131", "--dry-run"],
                       capture_output=True, text=True)
    assert r.returncode == rc and "Traceback" not in r.stderr
    assert all(c in getattr(r, stream) for c in checks)


def test_sweep_loops_and_failures(tmp_path, monkeypatch, capsys):
    (tmp_path / "factors.yaml").write_text("factors: {}\n")
    cfg1 = _write_sweep(tmp_path, {"top_k": [5]}, "factor_library: factors.yaml\ntop_k: 5\n")
    seen, cmds = [], []
    _patch_run(monkeypatch, cfg1, tmp_path / "o.duckdb",
               lambda cmd, **_: (seen.append(yaml.safe_load(Path(cmd[2]).read_text())),
                                 _fake_ok(cmd))[1])
    assert len(seen) == 1 and seen[0]["factor_library"].endswith("factors.yaml")
    assert yaml.safe_load(Path(seen[0]["factor_library"]).read_text()) == {"factors": {}}
    cfg2, out_db = _write_sweep(tmp_path, {"top_k": [5, 10]}), tmp_path / "s.duckdb"
    stats = {"total_return": 0.1, "sharpe": 1.0, "max_drawdown": -0.1}
    assert _patch_run(monkeypatch, cfg2, out_db, lambda cmd, **_: _fake_ok(cmd, stats, cmds)) == 0
    assert len(cmds) == 2 and all(
        "--no-report" in c and c[c.index("--out") + 1] == str(out_db) for c in cmds)
    with database.connect_result_db(str(out_db), read_only=True) as c:
        assert [c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("runs", "sweep_results")] == [2, 2]
    capsys.readouterr()
    never = tmp_path / "never.duckdb"
    rc_f = _patch_run(monkeypatch, cfg2, never,
                      lambda cmd, **_: subprocess.CompletedProcess(cmd, 1, "", "ValueError: boom"))
    assert rc_f == 1 and "结果已保存到" not in capsys.readouterr().out and not never.exists()
    noisy = "noise " + "x" * 500 + "\nTraceback:\nValueError: max_positions 必须是正整数: 0"
    _patch_run(monkeypatch, _write_sweep(tmp_path, {"top_k": [5]}), tmp_path / "o.duckdb",
               lambda cmd, **_: subprocess.CompletedProcess(cmd, 1, "", noisy))
    assert "ValueError: max_positions 必须是正整数: 0" in capsys.readouterr().out
