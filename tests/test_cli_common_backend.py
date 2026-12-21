"""DDUP_BACKEND 后端选择与 CLI 输入错误通道回归。"""

import sys
import types

import duckdb
import pytest

from research import cli_common


class _FakeBackend:
    closed = False

    def close(self):
        self.closed = True


def _run_main(monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["run.py", *argv])
    from scripts import run

    return run.main()


def test_load_backend_default_override_and_dep_err(tmp_path, monkeypatch):
    assert cli_common.DEFAULT_BACKEND == "adapters.tushare:TushareBackend"
    mod = types.ModuleType("fake_gold_backend_for_test")
    mod.FakeBackend = _FakeBackend
    monkeypatch.setitem(sys.modules, "fake_gold_backend_for_test", mod)
    monkeypatch.setenv("DDUP_BACKEND", "fake_gold_backend_for_test:FakeBackend")
    assert isinstance(cli_common._load_backend(), _FakeBackend)
    (tmp_path / "fake_broken_backend_for_test.py").write_text(
        "import definitely_missing_dep_xyz\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("DDUP_BACKEND", "fake_broken_backend_for_test:Backend")
    with pytest.raises(ModuleNotFoundError, match="definitely_missing_dep_xyz"):
        cli_common._load_backend()


@pytest.mark.parametrize("spec,setup_mod,match", [
    ("no_colon_here", None, "module:Class"),
    ("fake_gold_backend_for_test2:NoSuchClass", "fake_gold_backend_for_test2", "不存在"),
    ("nope_module_for_test:Nope", None, "模块不存在"),
    ("nope_pkg_for_test.sub:Nope", None, "模块不存在"),
], ids=["bad_spec", "missing_class", "missing_module", "missing_parent_package"])
def test_load_backend_errors(monkeypatch, spec, setup_mod, match):
    if setup_mod:
        monkeypatch.setitem(sys.modules, setup_mod, types.ModuleType(setup_mod))
    monkeypatch.setenv("DDUP_BACKEND", spec)
    with pytest.raises(ValueError, match=match):
        cli_common._load_backend()


def test_fail_and_validate_date_range(capsys):
    assert cli_common.fail("坏输入") == 1 and "错误：坏输入" in capsys.readouterr().err
    assert cli_common.validate_date_range("20240101", "20240630") is None
    for s, e, m in (("2024-01-01", "20240201", "8 位数字"), ("2024011", "20240201", "8 位数字"),
                    ("abcdefgh", "20240201", "8 位数字"), ("20240301", "20240201", "颠倒")):
        msg = cli_common.validate_date_range(s, e)
        assert msg is not None and m in msg


@pytest.mark.parametrize("fname,content,start,end,match", [
    ("s.yaml", None, "2024-01-01", "20240201", "8 位数字"),
    ("s.yaml", None, "20240630", "20240101", "颠倒"),
    ("nope.yaml", None, "20240101", "20240131", "不存在"),
    ("bad.yaml", "a: [\n", "20240101", "20240131", "解析失败"),
    ("list.yaml", "- a\n- b\n", "20240101", "20240131", "策略配置错误"),
], ids=["bad_date", "reversed_date", "missing_yaml", "bad_yaml", "non_mapping_yaml"])
def test_run_input_errors(tmp_path, monkeypatch, capsys, fname, content, start, end, match):
    p = tmp_path / fname
    if content is not None:
        p.write_text(content, encoding="utf-8")
    assert _run_main(monkeypatch, [str(p), "--start", start, "--end", end]) == 1
    assert match in capsys.readouterr().err


def test_dump_fixtures_bars_clause(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["dump_fixtures.py"])
    import scripts.dump_fixtures as mod

    clause = mod._bars_select_clause()
    assert clause.split(", ") == [f"s.{c}" for c in mod.BAR_COLUMNS]
    cols = ", ".join(f"{c} {'VARCHAR' if c in ('ts_code', 'trade_date') else 'DOUBLE'}"
                     for c in mod.BAR_COLUMNS)
    with duckdb.connect(":memory:") as c:
        c.execute(f"CREATE TABLE stk_factor_pro ({cols});"
                  "CREATE TABLE bak_basic (ts_code VARCHAR, trade_date VARCHAR, eps DOUBLE);"
                  f"SELECT {clause}, b.eps AS eps FROM stk_factor_pro s "
                  "LEFT JOIN bak_basic b ON b.ts_code=s.ts_code AND b.trade_date=s.trade_date")


def test_run_report_write_failure_clean_channel(tmp_path, monkeypatch, capsys):
    from scripts import run

    (yp := tmp_path / "s.yaml").write_text("initial_capital: 100000\n", encoding="utf-8")
    backend = _FakeBackend()

    class _Engine:
        def __init__(self, *a, **kw):
            pass

        def run(self, start, end):
            return {"statistics": {"total_return": 0.1}, "trade_log": []}

    monkeypatch.setattr(run, "load_strategy", lambda p: object())
    monkeypatch.setattr(run, "Engine", _Engine)
    monkeypatch.setattr(run, "generate_report", lambda *a, **k: (_ for _ in ()).throw(
        FileNotFoundError(2, "No such file or directory", "/nonexistent_dir/r.html")))
    monkeypatch.setattr(run.cli_common, "make_provider",
                        lambda: types.SimpleNamespace(backend=backend))
    assert _run_main(monkeypatch, [str(yp), "--start", "20240603", "--end", "20240628",
                                   "--report", str(tmp_path / "no_dir" / "r.html")]) == 1
    cap = capsys.readouterr()
    assert "无法写报告" in cap.err and "Traceback" not in cap.err
    assert "total_return" in cap.out and "report:" not in cap.out and backend.closed
