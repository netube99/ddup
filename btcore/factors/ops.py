"""Panel time-series (ts) and cross-section (xsec) operators and safe evaluator."""

import ast
import functools
import operator
from collections.abc import Callable
from typing import NamedTuple

import numpy as np
import pandas as pd

from btcore.factors.expr import _parse, coerce_all_nan_object_columns

_DATE, _SYMBOL = "trade_date", "symbol"

def _by_date(s: pd.Series, g: pd.Series | None = None):
    if g is None:
        return s.groupby(level=_DATE, sort=False)
    return s.groupby([s.index.get_level_values(_DATE), g], sort=False)

def _xrank(x: pd.Series, g: pd.Series | None = None) -> pd.Series:
    return _by_date(x, g).rank(pct=True)

def _xmean(x: pd.Series, g: pd.Series | None = None) -> pd.Series:
    return _by_date(x, g).transform("mean")

def _gshift(s: pd.Series, n: int) -> pd.Series:
    return s.groupby(level=_SYMBOL, sort=False).shift(n)

def _groll(s: pd.Series, n: int, method: str) -> pd.Series:
    rolled = getattr(s.groupby(level=_SYMBOL, sort=False).rolling(n), method)()
    return rolled.droplevel(0).reindex(s.index)

def _ts_ema(x: pd.Series, n: int) -> pd.Series:
    r = x.groupby(level=_SYMBOL, sort=False).ewm(span=n, adjust=False).mean()
    return (r.droplevel(0) if r.index.nlevels > x.index.nlevels else r).reindex(x.index)

def _moments(x: pd.Series, y: pd.Series, n: int, need_x: bool = False):
    mx, my = _groll(x, n, "mean"), _groll(y, n, "mean")
    cov, var_y = _groll(x * y, n, "mean") - mx * my, _groll(y * y, n, "mean") - my * my
    return cov, (_groll(x * x, n, "mean") - mx * mx if need_x else None), var_y

def _ts_beta(x: pd.Series, y: pd.Series, n: int) -> pd.Series:
    cov, _, var_y = _moments(x, y, n)
    return cov / var_y.where(var_y != 0)

def _ts_corr(x: pd.Series, y: pd.Series, n: int) -> pd.Series:
    cov, var_x, var_y = _moments(x, y, n, need_x=True)
    denom = np.sqrt(var_x * var_y)
    return cov / denom.where(denom != 0)

def _ts_resid_std(x: pd.Series, y: pd.Series, n: int) -> pd.Series:
    cov, var_x, var_y = _moments(x, y, n, need_x=True)
    return np.sqrt((var_x - cov * cov / var_y.where(var_y != 0)).clip(lower=0.0))

def _xs_zscore(x: pd.Series) -> pd.Series:
    g = _by_date(x)
    std = g.transform("std")
    return (x - g.transform("mean")) / std.where(std != 0)

def _xs_winsorize(x: pd.Series, p: float) -> pd.Series:
    g = _by_date(x)
    return x.clip(lower=g.transform("quantile", p), upper=g.transform("quantile", 1.0 - p))

def _xs_neutralize(x: pd.Series, g: pd.Series, size: pd.Series) -> pd.Series:
    """Daily OLS residual on industry dummies (drop_first=True) + size."""
    gv, sv, xv = g.to_numpy(), size.to_numpy(dtype=float), x.to_numpy(dtype=float)
    out = np.full(len(x), np.nan)
    for pos in _by_date(x).indices.values():
        g_d, y_d = gv[pos], xv[pos]
        valid = ~pd.isna(g_d)
        cats = np.unique(g_d[valid]) if valid.any() else ()
        n_dummy = max(len(cats) - 1, 0)
        mat = np.zeros((len(pos), n_dummy + 2), dtype=float)
        mat[:, 0], mat[:, -1] = 1.0, sv[pos]
        if n_dummy:
            mat[valid, 1:-1] = g_d[valid, None] == cats[1:][None, :]
        ok = ~np.isnan(y_d) & ~np.isnan(mat).any(axis=1)
        if ok.sum() <= mat.shape[1]:
            continue
        coef, *_ = np.linalg.lstsq(mat[ok], y_d[ok], rcond=None)
        resid = np.full(len(pos), np.nan)
        resid[ok] = y_d[ok] - mat[ok] @ coef
        out[pos] = resid
    return pd.Series(out, index=x.index)

class _Op(NamedTuple):
    fn: Callable
    n_series: int
    n_scalars: int
    axis: str
    shape: str = "preserve"
    group: bool = False
    scalar_kind: str = "window"
    win: tuple[int, int] = (1, 0)

_OPS: dict[str, _Op] = {
    "delay": _Op(_gshift, 1, 1, "ts"),
    "delta": _Op(lambda x, n: x - _gshift(x, n), 1, 1, "ts"),
    "roc": _Op(lambda x, n: x / (p := _gshift(x, n)).where(p != 0) - 1.0, 1, 1, "ts"),
    "ema": _Op(_ts_ema, 1, 1, "ts", win=(3, -1)),
    "ma": _Op(functools.partial(_groll, method="mean"), 1, 1, "ts", win=(1, -1)),
    **{k: _Op(functools.partial(_groll, method=k), 1, 1, "ts", win=(1, -1))
       for k in ("std", "sum", "max", "min")},
    **{k: _Op(fn, 2, 1, "ts", win=(1, -1))
       for k, fn in (("corr", _ts_corr), ("beta", _ts_beta), ("resid_std", _ts_resid_std))},
    "abs": _Op(np.abs, 1, 0, "xsec"), "log": _Op(np.log, 1, 0, "xsec"),
    "rank": _Op(_xrank, 1, 0, "xsec"), "zscore": _Op(_xs_zscore, 1, 0, "xsec"),
    "winsorize": _Op(_xs_winsorize, 1, 1, "xsec", scalar_kind="prob"),
    "group_rank": _Op(_xrank, 2, 0, "xsec"), "neutralize": _Op(_xs_neutralize, 3, 0, "xsec"),
    "mean": _Op(_xmean, 1, 0, "xsec", "collapse"),
    "group_mean": _Op(_xmean, 2, 0, "xsec", "collapse", True),
}
OP_NAMES = frozenset(_OPS)
_BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
           ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod,
           ast.FloorDiv: operator.floordiv}
_UNOPS = {ast.USub: operator.neg, ast.UAdd: operator.pos}
_CMPOPS = {ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt,
           ast.GtE: operator.ge, ast.Eq: operator.eq, ast.NotEq: operator.ne}
_FORBIDDEN = (ast.Attribute, ast.Subscript, ast.Lambda, ast.IfExp, ast.ListComp, ast.DictComp)
_WIN_NODES = (ast.Expression, ast.Constant, ast.BinOp, ast.UnaryOp, ast.Compare, ast.BoolOp)

def has_op_call(expr: str) -> bool:
    """Return True if expression contains any call node."""
    return any(isinstance(n, ast.Call) for n in ast.walk(_parse(expr)))

@functools.lru_cache(maxsize=None)
def validate_op_expr(expr: str) -> None:
    """Validate operator expression against whitelist syntax and arity rules."""
    for node in ast.walk(_parse(expr)):
        if isinstance(node, _FORBIDDEN):
            raise ValueError(f"表达式含禁止的语法: {expr}")
        if isinstance(node, ast.Compare) and len(node.ops) > 1:
            raise ValueError(f"不支持链式比较: {expr}")
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Name):
            raise ValueError(f"表达式含禁止的语法: {expr}")
        if (op := _OPS.get(node.func.id)) is None:
            raise ValueError(f"未知算子: {node.func.id} in {expr!r}")
        if node.keywords or len(node.args) != op.n_series + op.n_scalars:
            raise ValueError(f"算子 {node.func.id} 参数错误: {expr}")
        for arg in node.args[op.n_series:]:
            v = arg.value if isinstance(arg, ast.Constant) else None
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(f"算子 {node.func.id} 的标量参数必须是数字常量: {expr}")
            if op.scalar_kind == "window" and (not isinstance(v, int) or v < 1):
                raise ValueError(f"窗口参数必须是正整数: {expr}")
            if op.scalar_kind != "window" and not (0 < float(v) < 0.5):
                raise ValueError(f"winsorize 分位参数必须 ∈ (0, 0.5): {expr}")

def extract_op_names(expr: str, factor_names: set[str]) -> tuple[set[str], set[str]]:
    """Extract (base columns, factor references), excluding operator names."""
    names = {n.id for n in ast.walk(_parse(expr)) if isinstance(n, ast.Name)} - OP_NAMES
    return names - factor_names, names & factor_names

def infer_window(expr: str, ref_windows: dict[str, int]) -> int:
    """Infer required trading-day history rows including referenced factor windows."""
    def _walk(node: ast.AST) -> int:
        if isinstance(node, ast.Name):
            return ref_windows.get(node.id, 1)
        if isinstance(node, ast.Call):
            op = _OPS[node.func.id]
            child = max(_walk(a) for a in node.args[:op.n_series])
            if op.axis != "ts":
                return child
            return child + op.win[0] * int(node.args[-1].value) + op.win[1]
        if isinstance(node, _WIN_NODES):
            vals = (_walk(c) for c in ast.iter_child_nodes(node) if isinstance(c, ast.expr))
            return max(vals, default=1)
        raise ValueError(f"无法推导窗口的表达式: {expr}")
    return _walk(_parse(expr))

def collapse_kind(expr: str) -> str | None:
    """Return 'group', 'market', or None based on structural collapse ops in expr."""
    kinds = {
        "group" if op.group else "market"
        for n in ast.walk(_parse(expr))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        and (op := _OPS.get(n.func.id)) and op.shape == "collapse"
    }
    return "group" if "group" in kinds else ("market" if kinds else None)

def eval_op_expr(df: pd.DataFrame, expr: str) -> pd.Series:
    """Evaluate an operator expression on a (trade_date, symbol) panel."""
    validate_op_expr(expr)
    df = coerce_all_nan_object_columns(df)

    def _eval(node: ast.AST):
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ValueError(f"表达式常量必须是数字: {expr}")
            return float(node.value)
        if isinstance(node, ast.Name):
            if node.id not in df.columns:
                raise ValueError(f"未知列或因子引用 {node.id!r}: {expr}")
            return df[node.id]
        if isinstance(node, ast.BinOp) and (fn := _BINOPS.get(type(node.op))):
            return fn(_eval(node.left), _eval(node.right))
        if isinstance(node, ast.UnaryOp) and (fn := _UNOPS.get(type(node.op))):
            return fn(_eval(node.operand))
        if isinstance(node, ast.Compare) and (fn := _CMPOPS.get(type(node.ops[0]))):
            return fn(_eval(node.left), _eval(node.comparators[0])).astype(float)
        if isinstance(node, ast.BoolOp):
            fn = operator.and_ if isinstance(node.op, ast.And) else operator.or_
            return functools.reduce(fn, (_eval(v) != 0 for v in node.values)).astype(float)
        if isinstance(node, ast.Call):
            op = _OPS[node.func.id]
            return op.fn(*(_eval(a) for a in node.args[:op.n_series]),
                         *(a.value for a in node.args[op.n_series:]))
        raise ValueError(f"无法求值的表达式: {expr}")

    res = _eval(_parse(expr))
    return (res if isinstance(res, pd.Series) else pd.Series(res, index=df.index)).reindex(df.index)
