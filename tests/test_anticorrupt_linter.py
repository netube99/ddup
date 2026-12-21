"""反破坏 linter 测试。"""

import subprocess
import sys

import pytest

from scripts import check_anticorrupt as ac


def _tree(tmp_path, files: dict[str, str]):
    for rel, content in files.items():
        (p := tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)


def test_linter_passes_on_repo():
    r = subprocess.run([sys.executable, "scripts/check_anticorrupt.py"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("files,checker,expected", [
    ({"btcore/types.py": "from btcore.constants import X\n", "btcore/constants.py": ""},
     ac.check_types_constants_zero_dep, ("types.py",)),
    ({"btcore/match/core.py": "",
      "btcore/match/manual.py": "from btcore.match.conditions import x\n",
      "btcore/match/conditions.py": "from btcore.match.core import y\n"},
     ac.check_match_no_cross_import, ("manual.py",)),
    ({"btcore/stats.py": "import sqlite3\n"}, ac.check_stats_pure, ("sqlite3",)),
    ({"btcore/stats.py": "import duckdb\n"}, ac.check_stats_pure, ("duckdb",)),
    ({"btcore/factors/ops.py": "from btcore import database\n"},
     ac.check_factors_no_infra_deps, ("database",)),
    ({"btcore/a.py": "import btcore.b\n", "btcore/b.py": "import btcore.a\n"},
     ac.check_no_circular_imports, ("circular", "btcore.a", "btcore.b")),
], ids=["types_zero_dep", "match_cross_import", "stats_sqlite",
        "stats_duckdb", "factors_infra_dep", "circular_import"])
def test_rule_detected(tmp_path, files, checker, expected):
    _tree(tmp_path, files)
    errs = checker(str(tmp_path))
    assert errs and all(any(tok in e for e in errs) for tok in expected)


def test_strategies_onnx_rules(tmp_path):
    _tree(tmp_path, {"strategies/x/s.py": "import onnxruntime as ort\n",
                     "strategies/y/t.py": "from onnx import load\n"})
    errs = ac.check_strategies_no_onnx(str(tmp_path))
    assert any("onnxruntime" in e and "s.py line 1" in e for e in errs)
    assert any("onnx" in e and "t.py line 1" in e for e in errs)
    _tree(tmp_path, {"strategies/x/s.py": "sess = InferenceSession('m.onnx')\n",
                     "strategies/y/t.py": "sess = onnxruntime.InferenceSession('m.onnx')\n"})
    assert sum("InferenceSession" in e for e in ac.check_strategies_no_onnx(str(tmp_path))) == 2
    _tree(tmp_path, {
        "strategies/x/s.py": "from btcore.strategy import Strategy\n"
                             "def select(self, bars, snapshot, provider):\n"
                             "    return {\"buy\": [], \"sell\": []}\n",
        "strategies/y/t.py": "",
        "README.md": "onnx not scanned\n",
    })
    assert ac.check_strategies_no_onnx(str(tmp_path)) == []
