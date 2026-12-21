"""Factor expression parsing, validation, and evaluation."""

import ast
import functools

import pandas as pd


@functools.lru_cache(maxsize=None)
def _parse(expr: str) -> ast.Expression:
    try:
        return ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"invalid expression: {expr}") from exc

def extract_expr_names(expr: str) -> set[str]:
    """Return bare identifier names referenced in an expression."""
    return {n.id for n in ast.walk(_parse(expr)) if isinstance(n, ast.Name)}

@functools.lru_cache(maxsize=None)
def validate_expr(expr: str, engine: str = "numexpr") -> None:
    """Reject calls/attributes and trial-evaluate on a one-row DataFrame."""
    if any(isinstance(n, (ast.Call, ast.Attribute)) for n in ast.walk(_parse(expr))):
        raise ValueError(
            f"factor expressions must not contain function calls or attribute access: {expr}"
        )
    try:
        pd.DataFrame({n: [1.0] for n in extract_expr_names(expr)}).eval(expr, engine=engine)
    except Exception as exc:
        raise ValueError(f"invalid factor expression (engine={engine}): {expr}") from exc

def coerce_all_nan_object_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Cast all-NaN object columns to float64 so empty event tables yield NaN."""
    cols = [c for c in df.columns if df[c].dtype == object and df[c].isna().all()]
    if not cols:
        return df
    out = df.copy(deep=False)
    for col in cols:
        out[col] = out[col].astype("float64")
    return out

def where_mask(cond: pd.Series) -> pd.Series:
    """Normalize a where condition to boolean (NaN/0/False -> False)."""
    return cond if cond.dtype == bool else cond.fillna(False).astype(bool)

def evaluate_expr(
    df: pd.DataFrame, expr: str, where: str | None = None, engine: str = "numexpr"
) -> pd.Series:
    """Evaluate a pure pandas.eval expression with optional post-evaluation where mask."""
    validate_expr(expr, engine=engine)
    df = coerce_all_nan_object_columns(df)
    res = df.eval(expr, engine=engine)
    res = res if isinstance(res, pd.Series) else pd.Series(res, index=df.index)
    if where:
        validate_expr(where, engine=engine)
        res = res.where(where_mask(df.eval(where, engine=engine)))
    return res
