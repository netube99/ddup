import pandas as pd
import pytest

from btcore.factors.expr import evaluate_expr, extract_expr_names, validate_expr


def test_simple_and_where_expr():
    r1 = evaluate_expr(pd.DataFrame({"close": [10., 20., 5.]}, index=list("ABC")), "1 / close")
    assert (r1["A"], r1["B"], r1["C"]) == (0.1, 0.05, 0.2)
    df = pd.DataFrame({"pe_ttm": [10., 0., -5., 20.]}, index=list("ABCD"))
    r2 = evaluate_expr(df, "1 / pe_ttm", where="pe_ttm > 0")
    assert r2["A"] == pytest.approx(0.1) and r2["D"] == pytest.approx(0.05)
    assert pd.isna(r2["B"]) and pd.isna(r2["C"])

@pytest.mark.parametrize("expr", ["__import__('os').system('ls')", "foo.bar"])
def test_validate_rejects(expr):
    with pytest.raises(ValueError):
        validate_expr(expr)

@pytest.mark.parametrize("expr", ["1 / close + pe_ttm * 2 - 3", "pe_ttm > 0"])
def test_validate_accepts(expr):
    validate_expr(expr)

def test_extract_expr_names():
    assert extract_expr_names("close + pe_ttm * 2 - amount / vol") == {
        "close", "pe_ttm", "amount", "vol"
    }
