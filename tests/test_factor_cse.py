"""btcore.factors.cse tests: rewrite correctness and numerical equivalence."""

import pytest

from btcore.factors import cse, ops, plan
from tests.conftest import make_factor_panel
from tests.test_factor_library import _dates


def _ref(df, nodes):
    out = df.copy()
    for name, spec in nodes.items():
        s = ops.eval_op_expr(out, spec["expr"])
        out[name] = s.where(out.eval(spec["where"])) if spec.get("where") else s
    return out

def _eq(got, ref, cols):
    for c in cols:
        assert (got[c].isna() == ref[c].isna()).all(), c
        assert ((got[c] - ref[c]).abs().fillna(0) < 1e-12).all(), c

def test_rewrite_rules():
    dup = {"a": {"expr": "roc(close_hfq, 20)"}, "b": {"expr": "roc(close_hfq, 20)"}}
    out = cse.rewrite(dup)
    assert out["b"]["expr"] == "a" and out["a"]["expr"] == dup["b"]["expr"] == "roc(close_hfq, 20)"
    ow = cse.rewrite({"a": {"expr": "roc(close_hfq, 20)", "where": "close_hfq > 1"},
                      "b": {"expr": "roc(close_hfq, 20)"}})
    assert ow["b"]["expr"] != "a" and ow["a"].get("where") == "close_hfq > 1"
    oc = cse.rewrite({"f1": {"expr": "ma(close_hfq, 20) * 2"},
                      "f2": {"expr": "roc(close_hfq, 5) + ma(close_hfq, 20)"}})
    temps = [n for n in oc if n.startswith(cse.TEMP_PREFIX)]
    assert len(temps) == 1 and oc[temps[0]]["expr"] == "ma(close_hfq, 20)"
    assert temps[0] in oc["f1"]["expr"] and temps[0] in oc["f2"]["expr"]
    for nodes in (
        {"f1": {"expr": "mean(close_hfq) + 1"}, "f2": {"expr": "mean(close_hfq) * 2"}},
        {"f1": {"expr": "ma(close_hfq, 20) * 2"}, "f2": {"expr": "ma(close_hfq, 10) * 3"}},
    ):
        assert not any(n.startswith(cse.TEMP_PREFIX) for n in cse.rewrite(nodes))

@pytest.mark.parametrize("nodes,targets,expect_tmp", [
    ({"f1": {"expr": "ma(close_hfq, 20) * 2"},
      "f2": {"expr": "roc(close_hfq, 5) + ma(close_hfq, 20)"}}, ["f1", "f2"], True),
    ({"a": {"expr": "roc(close_hfq, 20)"}, "b": {"expr": "roc(close_hfq, 20)"}}, ["a", "b"], False),
    ({"f1": {"expr": "ma(close_hfq, 20)", "where": "close_hfq > 10.5"},
      "f2": {"expr": "ma(close_hfq, 20) * 2"}}, ["f1", "f2"], False),
], ids=["subexpr", "alias", "where_untouched"])
def test_materialize_equivalence(nodes, targets, expect_tmp):
    panel = make_factor_panel(_dates(40, "2024-01-01"), list("ABC"))
    p = plan.build_factor_plan(nodes, targets)
    assert bool(p["cse_temp"]) == expect_tmp if expect_tmp else True
    plan.materialize(panel, None, p)
    _eq(panel, _ref(panel, nodes), targets)
    assert all(t not in panel.columns for t in p["cse_temp"])
