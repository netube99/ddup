"""Anti-corruption linter for btcore (15 architectural invariants)."""
import ast
import contextlib
import re
import sys
from collections import defaultdict
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    with contextlib.suppress(Exception):
        _s.reconfigure(encoding="utf-8", errors="replace")

_SWITCHES = {
    "take_profit_mode", "trailing_tp", "trailing_conservative", "enable_take_profit",
    "enable_trailing_tp", "enable_stop_loss", "take_profit_pct", "trailing_tp_pct",
}
_OLD_API = (
    "StrategyAdapter", "FactorSpecItem", "FactorPipeline", "equal_weight_percentile",
    "CrossSection", "Factor", "FunctionFactor", "register_factor", "get_factor_definition",
)
_INFRA = ("engine", "match", "database", "provider", "backend")
_SQLITE_API = ("sqlite_master", "AUTOINCREMENT", "executescript", "lastrowid", "row_factory")
_OLD_MODS = ("base.py", "adapter.py", "compose.py", "pipeline.py")

def _parse(p: Path) -> ast.Module: return ast.parse(p.read_text("utf-8"))
def _py(d: Path):
    return (p for p in d.rglob("*.py") if "__pycache__" not in p.parts) if d.is_dir() else ()
def _is_infra(m: str) -> bool: return m.startswith("btcore.") and m.split(".")[1] in _INFRA
def _imports(p: Path, expand: bool = False):
    for n in ast.walk(_parse(p)):
        if isinstance(n, ast.ImportFrom) and n.level == 0:
            if expand and n.module == "btcore":
                yield from ((f"btcore.{a.name}", n.lineno) for a in n.names)
            elif n.module:
                yield n.module, n.lineno
        elif isinstance(n, ast.Import):
            yield from ((a.name, n.lineno) for a in n.names)
def _scan(root: Path, pred, label: str, expand: bool = False, skip: str = "") -> list[str]:
    return [f"VIOLATION: {label} '{m}': {p} line {ln}"
            for p in _py(root) if p.name != skip for m, ln in _imports(p, expand) if pred(m)]
def _fields(p: Path, cls: str, names: set[str], msg: str) -> list[str]:
    return ([] if not p.exists() else [msg.format(k=it.target.id, ln=it.lineno)
            for n in ast.walk(_parse(p)) if isinstance(n, ast.ClassDef) and n.name == cls
            for it in ast.walk(n) if isinstance(it, ast.AnnAssign)
            and isinstance(it.target, ast.Name) and it.target.id in names])

def check_factors_no_builtin(r: str) -> list[str]:
    p = Path(r, "btcore/factors/builtin.py")
    return [f"VIOLATION: factors/builtin.py must not exist: {p}"] if p.exists() else []
def check_engine_no_builtin_import(r: str) -> list[str]:
    p = Path(r, "btcore/engine.py")
    return ([] if not p.exists() else [f"VIOLATION: engine.py imports factors.builtin: line {ln}"
            for m, ln in _imports(p) if "builtin" in m and "factors" in m])
def check_holding_no_last_adj_factor(r: str) -> list[str]:
    return _fields(Path(r, "btcore/types.py"), "Holding", {"last_adj_factor"},
                   "VIOLATION: Holding has last_adj_factor field line {ln}")
def check_strategy_no_behavior_switches(r: str) -> list[str]:
    return _fields(Path(r, "btcore/strategy.py"), "Strategy", _SWITCHES,
                   "VIOLATION: Strategy ABC has behavior switch '{k}' line {ln}")
def check_factors_no_old_api(r: str) -> list[str]:
    d = Path(r, "btcore/factors")
    txt = (d / "__init__.py").read_text("utf-8") if (d / "__init__.py").exists() else ""
    return ([f"VIOLATION: btcore/factors/__init__.py exposes old API '{k}'" for k in _OLD_API
             if re.search(rf"\b{re.escape(k)}\b", txt)]
            + [f"VIOLATION: old factor module exists: btcore/factors/{f}" for f in _OLD_MODS
               if (d / f).exists()])
def check_btcore_no_user_layer_import(r: str) -> list[str]:
    return _scan(Path(r, "btcore"), lambda m: m.split(".")[0] in (
        "strategies", "factors", "adapters"), "btcore imports user layer")
def check_btcore_no_engine_import(r: str) -> list[str]:
    return _scan(Path(r, "btcore"), lambda m: m == "btcore.engine",
                 "btcore internal imports engine", skip="engine.py")
def check_factors_layer_deps(r: str) -> list[str]:
    bad = ("strategies", "research", "adapters", "scripts")
    return _scan(Path(r, "factors"), lambda m: m.split(".")[0] in bad
                 or (m.split(".")[0] == "btcore" and not m.startswith("btcore.factors")),
                 "factors layer imports")
def check_types_constants_zero_dep(r: str) -> list[str]:
    return [f"VIOLATION: btcore/{fn} {'relative import' if n.level else f'imports {n.module}'} "
            f"line {n.lineno}"
            for fn in ("types.py", "constants.py") if (p := Path(r, "btcore", fn)).exists()
            for n in ast.walk(_parse(p)) if isinstance(n, ast.ImportFrom)
            and (n.level > 0 or (n.module and n.module.split(".")[0] == "btcore"))]
def check_match_no_cross_import(r: str) -> list[str]:
    return [f"VIOLATION: btcore/match/{fn} imports '{m}' line {ln}"
            for fn in ("manual.py", "conditions.py") if (p := Path(r, "btcore/match", fn)).exists()
            for m, ln in _imports(p) if m.startswith("btcore.match") and m != "btcore.match.core"]
def check_stats_pure(r: str) -> list[str]:
    p = Path(r, "btcore/stats.py")
    return ([] if not p.exists() else [f"VIOLATION: stats.py imports '{m}' line {ln}"
            for m, ln in _imports(p, True) if m in ("sqlite3", "duckdb") or _is_infra(m)])
def check_factors_no_infra_deps(r: str) -> list[str]:
    return _scan(Path(r, "btcore/factors"), _is_infra, "btcore/factors imports", expand=True)
def check_no_circular_imports(r: str) -> list[str]:
    """Detect cycles in top-level btcore module import graph."""
    base = Path(r)
    mods = {".".join(p.relative_to(base).with_suffix("").parts): p
            for p in _py(base / "btcore") if p.name != "__init__.py"}
    adj: dict[str, set[str]] = defaultdict(set)
    for mod, p in mods.items():
        parts = mod.split(".")
        for n in _parse(p).body:
            tgts = ([n.module or ""] if not n.level else
                    [".".join([*parts[:-n.level], n.module or ""])]) if (
                isinstance(n, ast.ImportFrom) and n.level <= 2) else (
                [a.name for a in n.names] if isinstance(n, ast.Import) else ())
            adj[mod].update(t for t in tgts if t in mods)
    errs, state, stack = [], {}, []
    def dfs(u: str) -> None:
        state[u] = 1
        stack.append(u)
        for v in sorted(adj[u]):
            if not state.get(v):
                dfs(v)
            elif state[v] == 1:
                errs.append("VIOLATION: circular import: "
                            + " -> ".join([*stack[stack.index(v):], v]))
        stack.pop()
        state[u] = 2
    for node in sorted(adj):
        if not state.get(node):
            dfs(node)
    return errs
def check_no_sqlite_residue(r: str) -> list[str]:
    """Enforce DuckDB-only source layers (btcore/research/scripts/adapters)."""
    self_p = Path(__file__).resolve()
    files = [p for layer in ("btcore", "research", "scripts", "adapters")
             for p in _py(Path(r, layer)) if p.resolve() != self_p]
    return ([f"VIOLATION: sqlite3 import: {p.as_posix()} line {ln}" for p in files
             for m, ln in _imports(p) if m == "sqlite3" or m.startswith("sqlite3.")]
            + [f"VIOLATION: sqlite residue '{t}': {p.as_posix()} line {ln}" for p in files
               for ln, line in enumerate(p.read_text("utf-8").splitlines(), 1)
               for t in _SQLITE_API if t in line])
def check_strategies_no_onnx(r: str) -> list[str]:
    """Forbid strategy-side onnx/onnxruntime imports and InferenceSession calls."""
    sd = Path(r, "strategies")
    return (_scan(sd, lambda m: m.split(".")[0] in ("onnx", "onnxruntime"),
                  "strategies must not import")
            + [f"VIOLATION: strategies InferenceSession: {p} line {n.lineno}"
               for p in _py(sd) for n in ast.walk(_parse(p))
               if getattr(n, "id", getattr(n, "attr", None)) == "InferenceSession"])

_CHECKS = (
    check_factors_no_builtin, check_engine_no_builtin_import, check_holding_no_last_adj_factor,
    check_strategy_no_behavior_switches, check_factors_no_old_api,
    check_btcore_no_user_layer_import, check_btcore_no_engine_import, check_factors_layer_deps,
    check_types_constants_zero_dep, check_match_no_cross_import, check_stats_pure,
    check_factors_no_infra_deps, check_no_circular_imports, check_no_sqlite_residue,
    check_strategies_no_onnx,
)
def main() -> None:
    if errs := [e for fn in _CHECKS for e in fn(str(Path(__file__).resolve().parent.parent))]:
        sys.exit("反腐检查失败:\n" + "\n".join(f"  - {e}" for e in errs))
    print("反腐检查通过 OK")

if __name__ == "__main__":
    main()
