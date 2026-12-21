"""TDD 审查回归 — DuckDB 迁移残留清零与生态利用（F-HYG / F-PERF）。"""

import re
import tomllib
from pathlib import Path

from scripts import check_anticorrupt as ac

ROOT = Path(__file__).resolve().parents[1]
SKIP = {".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
        "node_modules"}
_IMP_RE = re.compile(r"^\s*(?:import\s+sqlite3\b|from\s+sqlite3\b)", re.MULTILINE)
_API_RE = re.compile(r"\b(?:sqlite_master|AUTOINCREMENT|executescript|lastrowid|row_factory)\b")


def test_repo_zero_sqlite_and_legacy_db_files():
    assert ac.check_no_sqlite_residue(str(ROOT)) == []
    linter = ROOT / "scripts" / "check_anticorrupt.py"
    hits = []
    for layer in ("btcore", "research", "scripts", "adapters"):
        for p in (ROOT / layer).rglob("*.py") if (ROOT / layer).is_dir() else ():
            if p == linter or (SKIP & set(p.parts)):
                continue
            txt, rel = p.read_text("utf-8"), p.relative_to(ROOT)
            if _IMP_RE.search(txt):
                hits.append(f"{rel}: sqlite3 import")
            hits.extend(f"{rel}: {m.group(0)}" for m in _API_RE.finditer(txt))
    assert hits == []
    assert [str(p.relative_to(ROOT)) for p in ROOT.rglob("*.db")
            if p.is_file() and not (SKIP & set(p.parts))] == []


def test_rule14_detects_imports_and_api(tmp_path):
    for rel, txt in {
        "btcore/database.py": "import sqlite3\n",
        "research/legacy.py": "from sqlite3 import connect\n",
        "adapters/old.py": "",
        "scripts/m.py": '# AUTOINCREMENT\nSQL="SELECT * FROM sqlite_master"\n',
    }.items():
        (p := tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        p.write_text(txt, "utf-8")
    errs = ac.check_no_sqlite_residue(str(tmp_path))
    assert any("sqlite3 import" in e and "btcore/database.py" in e for e in errs)
    assert any("sqlite3 import" in e and "research/legacy.py" in e for e in errs)
    assert not any("adapters/old.py" in e for e in errs)
    assert any("AUTOINCREMENT" in e for e in errs) and any("sqlite_master" in e for e in errs)


def test_pyproject_and_lock_pin_duckdb():
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]["dependencies"]
    ddb = [d for d in deps if d.lower().startswith("duckdb")]
    assert ddb and any(">=1.5" in d and "<2" in d for d in ddb)
    assert not [d for d in deps if "sqlite" in d.lower()]
    m = re.search(r'\[\[package\]\]\nname = "duckdb"\nversion = "([^"]+)"',
                  (ROOT / "uv.lock").read_text("utf-8"))
    assert m and (1, 5) <= tuple(int(x) for x in m.group(1).split(".")[:2]) < (2, 0)
