"""factor_eval CLI 口径测试 — warmup / 坍缩因子 / PIT 过滤。"""

import sys

import numpy as np
import pandas as pd
import pytest

from research.factor_eval import calc_ic_decay, run_eval
from tests.conftest import MockDataBackend

_LIB_YAML = ('factors:\n  gold_ma20:\n    expr: "close_hfq / ma(close_hfq, 20) - 1"\n'
             '    description: "临时本地因子库因子"\n')
_COLLAPSE_MSG = "坍缩因子不做截面 IC（时序含义，见 docs §16.5）"


def _ev(capsys, factors, start="20240603", end="20240628", rc=0, backend=None, **kw):
    assert run_eval(backend or MockDataBackend(), factors, start, end, **kw) == rc
    cap = capsys.readouterr()
    return cap.out if rc == 0 else cap.out + cap.err


def test_warmup_next_open_and_pit_filter(capsys):
    out = _ev(capsys, ["mom5"], "20240610")
    assert "warmup: 20230611 ~ 20240610" in out and "IC 汇总" in out
    o2 = _ev(capsys, ["mom5"], exec_price="next-open")
    assert "可交易口径 T+1开盘买" in o2 and "IC 汇总" in o2
    b = MockDataBackend()
    b.get_index_members = lambda codes, start, end: {
        "20240601": {"000001.SZ", "000002.SZ", "600036.SH"},
        "20240615": {"000001.SZ", "000002.SZ", "600036.SH", "600519.SH"}}
    line = next(x for x in _ev(capsys, ["mom5"], backend=b, universe="CSI300").splitlines()
                if "PIT 成分过滤后" in x)
    assert 0 < int(line.split(":")[-1].strip().split()[0]) < 4 * 21


def test_collapse_factor_modes(capsys, monkeypatch):
    out = _ev(capsys, ["pct_above_ma20"])
    assert "坍缩因子 pct_above_ma20: 全市场广度口径" in out and _COLLAPSE_MSG in out
    ic_part, lay_part = out.split("IC 汇总")[1].split("分层回测")
    ic_l = [x for x in ic_part.splitlines() if "pct_above_ma20" in x]
    lay_l = [x for x in lay_part.splitlines() if "pct_above_ma20" in x]
    assert ic_l and all("IR=" not in x and "Win=" not in x for x in ic_l)
    assert lay_l and all("Q1" not in x for x in lay_l)
    out2 = _ev(capsys, ["pct_above_ma20", "mom5"])
    mom_l = [x for x in out2.split("IC 汇总")[1].split("分层回测")[0].splitlines() if "mom5" in x]
    assert mom_l and any("IR=" in x for x in mom_l) and _COLLAPSE_MSG in out2
    out3 = _ev(capsys, ["pct_above_ma20"], decay="1,5")
    assert _COLLAPSE_MSG in out3
    assert not any("pct_above_ma20" in x and "RankIC" in x for x in out3.splitlines())
    fake = {"parent": {"expr": "close_hfq / breadth"}, "breadth": {"expr": "mean(close_hfq > 0)"}}
    monkeypatch.setattr("research.factor_eval.load_library", lambda path=None: fake)
    assert "嵌套坍缩" in _ev(capsys, ["parent"], rc=1)


def test_local_factor_library_and_cli(capsys, tmp_path, monkeypatch):
    import scripts.factor_eval as cli

    (lib_p := tmp_path / "factors.yaml").write_text(_LIB_YAML)
    lib = str(lib_p)
    assert all(k in _ev(capsys, ["gold_ma20"], library_path=lib) for k in ("gold_ma20", "IC 汇总"))
    msg = _ev(capsys, ["mom5"], rc=1, library_path=lib)
    assert "未知因子 'mom5'" in msg and "gold_ma20" in msg

    class _Closable(MockDataBackend):
        def close(self):
            pass

    monkeypatch.setattr(cli.cli_common, "make_provider",
                        lambda: type("_P", (), {"backend": _Closable()})())
    monkeypatch.setattr(sys, "argv", ["factor_eval.py", "gold_ma20", "--start", "20240603",
                                      "--end", "20240628", "--factor-library", lib])
    assert cli.main() == 0
    cli_out = capsys.readouterr().out
    assert "gold_ma20" in cli_out and "IC 汇总" in cli_out


@pytest.mark.parametrize("factors,kw,match", [
    (["no_such_factor"], {}, "未知因子"),
    ([], {}, "至少需要一个因子名称"),
    (["mom5"], {"forward": 0}, "--forward 前瞻天数需为正整数"),
    (["mom5"], {"forward": -1}, "--forward 前瞻天数需为正整数"),
    (["mom5"], {"decay": "-1,5"}, "--decay 前瞻天数需为正整数"),
], ids=["unknown", "empty", "forward_zero", "forward_neg", "decay_neg"])
def test_bad_eval_args_rejected(capsys, factors, kw, match):
    assert match in _ev(capsys, factors, "20240610", rc=1, **kw)


def test_calc_ic_decay_open_hfq_and_index_order():
    ds = ["20240603", "20240604", "20240605", "20240606", "20240607", "20240610", "20240611"]
    idx = pd.MultiIndex.from_product([ds, [f"S{i}" for i in range(8)]],
                                     names=["trade_date", "symbol"])
    rng = np.random.RandomState(7)
    close = pd.Series(rng.uniform(10, 20, len(idx)), index=idx)
    factor, prev_c = close.groupby("symbol").shift(-1) / close - 1, close.groupby("symbol").shift(1)
    t_c = calc_ic_decay(factor, close, [1, 3])
    t_o = calc_ic_decay(factor, close, [1, 3], open_hfq=prev_c * rng.uniform(0.9, 1.0, len(idx)))
    assert t_c["rank_ic_mean"].loc[1] > 0.5
    assert t_o["rank_ic_mean"].loc[1] < t_c["rank_ic_mean"].loc[1]
    assert np.allclose(calc_ic_decay(factor, close, [1], open_hfq=prev_c)["rank_ic_mean"].iloc[0],
                       t_c["rank_ic_mean"].loc[1], equal_nan=True)
    t_s = calc_ic_decay(factor.swaplevel(0, 1).sort_index(),
                        close.swaplevel(0, 1).sort_index(), [1, 3])
    for col in ("rank_ic_mean", "ic_mean"):
        assert np.allclose(t_c[col].values, t_s[col].values, equal_nan=True)
