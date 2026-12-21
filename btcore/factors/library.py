"""Factor library loader, validator, DAG evaluator, and streaming breadth runner."""

from math import isfinite
from pathlib import Path

import pandas as pd
import yaml

from btcore.factors import ops
from btcore.factors.expr import evaluate_expr, extract_expr_names, validate_expr, where_mask

_DEFAULT_PATH = Path(__file__).resolve().parents[2] / "factors" / "library.yaml"
_RESERVED_NAMES = frozenset({
    "open", "high", "low", "close", "vol", "amount", "adj_factor", "pre_close",
    "up_limit", "down_limit", "open_hfq", "high_hfq", "low_hfq", "close_hfq",
    "pct_chg", "idx_ret", "log_mktcap", "industry",
}) | ops.OP_NAMES

class _UniqueKeyLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = {}
        for k_node, v_node in node.value:
            if (key := self.construct_object(k_node, deep=deep)) in mapping:
                raise ValueError(f"因子库重复键 {key!r}（line {k_node.start_mark.line + 1}）")
            mapping[key] = self.construct_object(v_node, deep=deep)
        return mapping

def _validate_text(text: str, allow_ops: bool) -> bool:
    has_op = ops.has_op_call(text)
    if has_op and not allow_ops:
        raise ValueError("expr 无算子调用，where 不允许算子")
    (ops.validate_op_expr if has_op else validate_expr)(text)
    return has_op

def load_library(path: str | None = None) -> dict[str, dict]:
    """Load, validate expressions/reserved names, and cycle-check a factor YAML library."""
    lib_path = Path(path) if path else _DEFAULT_PATH
    with open(lib_path, encoding="utf-8") as f:
        factors = (yaml.load(f, Loader=_UniqueKeyLoader) or {}).get("factors")
    if not isinstance(factors, dict):
        raise ValueError(f"因子库缺少 factors mapping: {lib_path}")
    for name, spec in factors.items():
        if name in _RESERVED_NAMES:
            raise ValueError(f"因子名 {name!r} 与保留列名/算子名冲突: {lib_path}")
        if not isinstance(spec, dict) or "expr" not in spec:
            raise ValueError(f"因子 {name!r} 缺少 expr: {lib_path}")
        try:
            expr, where = spec["expr"], spec.get("where")
            for field, val in (("expr", expr), ("where", where)):
                if (field == "expr" or val is not None) and not isinstance(val, str):
                    raise ValueError(f"{field} 必须是字符串: {val!r}")
            has_op = _validate_text(expr, True)
            if where:
                _validate_text(where, has_op)
        except ValueError as exc:
            raise ValueError(f"因子 {name!r} 表达式非法: {exc}") from exc
    _check_cycles(factors)
    return factors

def compute_factors(
    names: list[str], df: pd.DataFrame, library: dict | None = None
) -> pd.DataFrame:
    """Evaluate requested factors on a prepared DataFrame."""
    lib = library if library is not None else load_library()
    work, memo, result = df.copy(), {}, {}
    for n in names:
        try:
            result[n] = _eval_named(n, work, lib, memo)
        except ValueError as exc:
            raise ValueError(f"计算入口因子 '{n}' 时出错:\n  {exc}") from exc
    return pd.DataFrame(result)

def resolve_spec(spec: dict, library: dict | None = None) -> dict:
    """Validate and normalize a strategy factor_specs entry referencing the library."""
    if "expr" in spec:
        raise ValueError("factor_specs 只允许引用 factor: name，请先在 library.yaml 登记")
    if not (name := spec.get("factor")):
        raise ValueError(f"factor_specs 条目缺少 factor 键: {spec!r}")
    _get_spec(name, library if library is not None else load_library())
    w = spec.get("weight", 1.0)
    if isinstance(w, bool) or not isinstance(w, (int, float)) or not isfinite(w):
        raise ValueError(f"factor_specs 条目 weight 必须是有限数值: {w!r}")
    for flag in ("ascending", "materialize_only"):
        if not isinstance(spec.get(flag, False), bool):
            raise ValueError(f"factor_specs 条目 {flag} 必须是 bool: {spec.get(flag)!r}")
    return {"name": name, "weight": w, "ascending": spec.get("ascending", False),
            "materialize_only": spec.get("materialize_only", False)}

def resolve_closure(names: list[str], library: dict | None = None) -> dict[str, dict]:
    """Return transitive factor dependency closure {name: spec}."""
    lib = library if library is not None else load_library()
    lib_names, closure, stack = set(lib), {}, list(names)
    while stack:
        if (name := stack.pop()) not in closure:
            closure[name] = spec = _get_spec(name, lib)
            stack.extend(spec_names(spec, lib_names)[1])
    return closure

def spec_names(spec: dict, factor_names: set[str]) -> tuple[set[str], set[str]]:
    """Return (base columns, factor references) across expr and optional where."""
    cols, refs = set(), set()
    for text in filter(None, (spec["expr"], spec.get("where"))):
        if ops.has_op_call(text):
            c, r = ops.extract_op_names(text, factor_names)
        else:
            ns = extract_expr_names(text)
            c, r = ns - factor_names, ns & factor_names
        cols, refs = cols | c, refs | r
    return cols, refs

def eval_spec(df: pd.DataFrame, spec: dict) -> pd.Series:
    """Evaluate a single factor spec with unified post-evaluation where masking."""
    if not ops.has_op_call(spec["expr"]):
        return evaluate_expr(df, spec["expr"], where=spec.get("where"))
    vals = ops.eval_op_expr(df, spec["expr"])
    return vals.where(where_mask(ops.eval_op_expr(df, w))) if (w := spec.get("where")) else vals

def compute_breadth(
    factor_name: str, backend, lib: dict, start: str, end: str,
    *, benchmark: str | None = None, chunk_days: int = 60,
) -> pd.Series:
    """Stream-compute a collapse factor with full prefix carry for exact rolling parity."""
    from btcore.factors import plan as fp

    if not (kind := ops.collapse_kind(_get_spec(factor_name, lib)["expr"])):
        raise ValueError(f"compute_breadth 仅支持坍缩因子，{factor_name!r} 是保形因子")
    fplan = fp.build_factor_plan(resolve_closure([factor_name], lib), [factor_name])
    calendar = backend.get_calendar(start, end)
    if not len(calendar):
        return pd.Series(dtype=float)

    lookback = fp.to_calendar_days(max(fplan["windows"].values(), default=1))
    cal_start = (pd.Timestamp(calendar[0]) - pd.Timedelta(days=lookback)).strftime("%Y%m%d")
    base_cols = fp.expand_columns(fplan["main_columns"] | fplan["breadth_columns"])
    pn = fplan["needs"]
    needs = {"industry_main": pn["industry_main"] or pn["industry_breadth"],
             "mktcap_main": pn["mktcap_main"] or pn["mktcap_breadth"], "index": pn["index"]}
    results, carry = [], None
    for i in range(0, len(calendar), chunk_days):
        a_start, a_end = calendar[i], calendar[min(i + chunk_days, len(calendar)) - 1]
        base = backend.query_bars(None, cal_start if i == 0 else a_start, a_end, columns=base_cols)
        df = base if carry is None else pd.concat([carry, base])
        if df.empty:
            continue
        df.sort_index(inplace=True)
        raw_cols = list(df.columns)
        fp.derive_fields(df)
        if any(needs.values()):
            fp.ensure_pseudo_columns(df, needs, "main", backend=backend, benchmark=benchmark)
        vals = compute_factors([factor_name], df, lib)[factor_name]
        daily = (
            vals.groupby([vals.index.get_level_values("trade_date"), df["industry"].to_numpy()])
            .first().groupby(level="trade_date").mean()
            if kind == "group" else vals.groupby(level="trade_date").first()
        )
        results.append(daily.loc[a_start:a_end])
        carry = df[raw_cols]
    return pd.concat(results) if results else pd.Series(dtype=float)

def _get_spec(name: str, library: dict) -> dict:
    if name not in library:
        raise ValueError(f"未知因子 {name!r}，可用: {sorted(library)}")
    return library[name]

def _check_cycles(factors: dict[str, dict]) -> None:
    names, color = set(factors), dict.fromkeys(factors, 0)
    def visit(name: str, trail: list[str]) -> None:
        color[name] = 1
        for ref in spec_names(factors[name], names)[1]:
            if color[ref] == 1:
                raise ValueError(f"因子引用存在环: {' -> '.join([*trail, name, ref])}")
            if color[ref] == 0:
                visit(ref, [*trail, name])
        color[name] = 2
    for name in names:
        if color[name] == 0:
            visit(name, [])

def _eval_named(name: str, df: pd.DataFrame, lib: dict, memo: dict[str, pd.Series]) -> pd.Series:
    if name in memo:
        return memo[name]
    if name in df.columns:
        return memo.setdefault(name, df[name])
    spec = _get_spec(name, lib)
    for ref in spec_names(spec, set(lib))[1]:
        if ref not in df.columns:
            try:
                df[ref] = _eval_named(ref, df, lib, memo)
            except ValueError as exc:
                msg = f"计算因子 '{name}' 时依赖因子 '{ref}' 求值失败:\n  {exc}"
                raise ValueError(msg) from exc
    try:
        return memo.setdefault(name, eval_spec(df, spec))
    except Exception as exc:
        missing = sorted(c for c in spec_names(spec, set())[0] if c not in df.columns)
        tail = f"\n  缺少列: {missing}（不在数据面板中）" if missing else ""
        raise ValueError(f"因子 '{name}' 求值失败: {exc}{tail}") from exc
