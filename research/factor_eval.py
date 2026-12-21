"""因子评估工具 — 向量化 IC / 分层回测 / 衰减分析 / 评估编排。"""

import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

from btcore.factors import ops
from btcore.factors import plan as factor_plan
from btcore.factors.library import compute_breadth, compute_factors, load_library, resolve_closure
from btcore.factors.plan import derive_fields, ensure_pseudo_columns
from btcore.filters import resolve_index_snapshots
from btcore.ml import runtime as ml_runtime
from btcore.ml.dataset import apply_pit_membership
from btcore.ml.spec import ModelSpec

_UNIVERSE_MAP = {"CSI300": "000300.SH", "CSI500": "000905.SH", "CSI1000": "000852.SH"}


def _fmt_number(x) -> str:
    return "—" if x is None or (isinstance(x, float) and pd.isna(x)) else f"{x:.4f}"


def _err(msg: str) -> int:
    print(f"错误：{msg}", file=sys.stderr)
    return 1


def _section(title: str) -> None:
    print(f"\n{'=' * 60}\n  {title}\n{'=' * 60}")


def _forward_returns(close_hfq: pd.Series, h: int, open_hfq: pd.Series | None = None) -> pd.Series:
    base = open_hfq.groupby("symbol").shift(-1) if open_hfq is not None else close_hfq
    return (close_hfq.groupby("symbol").shift(-h) / base - 1).rename("fwd_ret")


def _group_corr(df: pd.DataFrame, date_col: str, rank: bool) -> pd.Series:
    g0 = df.groupby(level=date_col, sort=True)
    f = g0["factor"].rank() if rank else df["factor"]
    r = g0["fwd_ret"].rank() if rank else df["fwd_ret"]
    tmp = pd.DataFrame({"f": f, "r": r}, index=df.index)
    g = tmp.groupby(level=date_col, sort=True)
    fd, rd = tmp["f"] - g["f"].transform("mean"), tmp["r"] - g["r"].transform("mean")
    num = (fd * rd).groupby(level=date_col, sort=True).sum()
    den = np.sqrt(
        (fd * fd).groupby(level=date_col, sort=True).sum()
        * (rd * rd).groupby(level=date_col, sort=True).sum()
    )
    return (num / den.where(den > 0)).where(g["f"].count() >= 3)


def calc_ic(factor_values: pd.Series, forward_returns: pd.Series,
            date_col: str = "trade_date") -> tuple[pd.Series, pd.Series]:
    """计算每日截面 Pearson IC 和 Spearman Rank IC（向量化）。"""
    df = pd.DataFrame({"factor": factor_values, "fwd_ret": forward_returns}).dropna()
    if df.empty:
        return pd.Series(dtype=float), pd.Series(dtype=float)
    return _group_corr(df, date_col, False), _group_corr(df, date_col, True)


def calc_layered_returns(factor_values: pd.Series, forward_returns: pd.Series,
                         n_quantiles: int = 5,
                         date_col: str = "trade_date") -> dict[int, pd.Series]:
    """分层回测：按因子值分 N 档等权持有，返回 {q: 累计收益 Series}。"""
    df = pd.DataFrame({"factor": factor_values, "fwd_ret": forward_returns}).dropna()
    if df.empty:
        return {}
    df["q"] = df.groupby(level=date_col, group_keys=False)["factor"].transform(
        lambda x: pd.qcut(x, n_quantiles, labels=False, duplicates="drop") + 1
    )
    dq = df.groupby([date_col, "q"])["fwd_ret"].mean().unstack("q")
    return {int(q): (1 + dq[q].dropna()).cumprod() for q in sorted(dq.columns)}


def summarize_ic(ic_series: pd.Series) -> dict:
    """IC 汇总统计；空序列返回 NaN 且 n_days=0。"""
    ic = ic_series.dropna()
    if ic.empty:
        nan = float("nan")
        return {"ic_mean": nan, "ic_std": nan, "icir": nan, "ic_positive_ratio": nan, "n_days": 0}
    m, s = float(ic.mean()), float(ic.std(ddof=1))
    return {"ic_mean": m, "ic_std": s, "icir": m / s if s > 0 else 0.0,
            "ic_positive_ratio": float((ic > 0).mean()), "n_days": len(ic)}


def calc_factor_corr(factor_df: pd.DataFrame, date_col: str = "trade_date") -> pd.DataFrame:
    """计算因子截面相关性矩阵（按日求 Pearson corr，再逐对取均值）。"""
    if factor_df.empty or factor_df.shape[1] < 2:
        return pd.DataFrame()
    mats = [gc.corr() for _, g in factor_df.groupby(level=date_col, group_keys=False)
            if (gc := g.dropna(axis=1, how="all").dropna(axis=0)).shape[0] >= 3
            and gc.shape[1] >= 2]
    if not mats:
        return pd.DataFrame(np.nan, index=factor_df.columns, columns=factor_df.columns)
    return (pd.concat(mats).groupby(level=0).mean()
            .reindex(index=factor_df.columns, columns=factor_df.columns))


def calc_ic_decay(factor_values: pd.Series, close_hfq: pd.Series, horizons: list[int],
                  date_col: str = "trade_date", open_hfq: pd.Series | None = None) -> pd.DataFrame:
    """多前瞻期 IC 衰减汇总表（index=horizon）。"""
    if any(h <= 0 for h in horizons):
        raise ValueError(f"horizons 需为正整数天数: {horizons}")
    rows = []
    for h in horizons:
        ic, ric = calc_ic(factor_values, _forward_returns(close_hfq, h, open_hfq), date_col)
        p, s = summarize_ic(ic), summarize_ic(ric)
        rows.append({"horizon": h, "ic_mean": p["ic_mean"], "ic_ir": p["icir"],
                     "ic_win": p["ic_positive_ratio"], "rank_ic_mean": s["ic_mean"],
                     "rank_ic_ir": s["icir"], "rank_ic_win": s["ic_positive_ratio"],
                     "n_days": p["n_days"]})
    return pd.DataFrame(rows).set_index("horizon")


def run_eval(
    backend, factor_names: list[str], start: str, end: str,
    model_path: str | None = None, universe: str | None = None, forward: int = 5,
    decay: str | None = None, n_quantiles: int = 5, benchmark: str | None = None,
    exec_price: str = "close", library_path: str | None = None,
) -> int:
    """因子评估主流程（exec_price='close'|'next-open'，支持 panel scope ML 模型）。"""
    if forward <= 0:
        return _err("--forward 前瞻天数需为正整数")
    model_spec = None
    if model_path:
        try:
            model_spec = ModelSpec.from_dict(Path(model_path).stem, {"artifact": model_path}, "")
        except ValueError as exc:
            return _err(f"模型加载失败: {exc}")
        if model_spec.scope != "panel":
            return _err("--model 只支持 panel scope 模型（holding scope 无物化列）")

    factor_names = list(dict.fromkeys((model_spec.features if model_spec else []) + factor_names))
    if not factor_names and model_spec is None:
        return _err("至少需要一个因子名称")
    library = load_library(library_path)
    if library_path:
        print(f"因子库: {library_path}")
    if bad := [n for n in factor_names if n not in library]:
        return _err(f"未知因子 '{bad[0]}'，可用: {sorted(library)}")

    horizons = [int(h.strip()) for h in decay.split(",") if h.strip()] if decay else []
    if decay and not horizons:
        return _err("--decay 需要至少一个天数")
    if decay and any(h <= 0 for h in horizons):
        return _err("--decay 前瞻天数需为正整数")

    exec_lbl = "研究口径 T收盘买" if exec_price == "close" else "可交易口径 T+1开盘买"
    fwd_lbl = f"{horizons} (衰减模式)" if decay else f"{forward}d"
    print(f"因子: {', '.join(factor_names)}\n"
          f"区间: {start} ~ {end}  |  前瞻: {fwd_lbl}  |  分档: {n_quantiles}  |  {exec_lbl}")

    pit_members, symbols = None, None
    if universe:
        idx_code = _UNIVERSE_MAP.get(universe.upper(), universe)
        print(f"股池: {idx_code}")
        idx_map = resolve_index_snapshots(backend, [idx_code], start, end)
        if not idx_map:
            print(f"警告：{idx_code} 在区间内无成分数据", file=sys.stderr)
        symbols = sorted(set().union(*idx_map.values()))
        if not symbols:
            return _err("未找到任何成分股")
        pit_members = idx_map
    else:
        print("股池: 全市场")

    nodes = resolve_closure(factor_names, library)
    fplan = factor_plan.build_factor_plan(nodes, factor_names)
    raw = set(fplan["main_columns"]) | {"open", "high", "low", "close", "adj_factor", "pre_close"}
    if model_spec is not None:
        raw |= set(model_spec.raw_features)
    req_cols = factor_plan.expand_columns(raw)
    w_start = (pd.Timestamp(start) - pd.Timedelta(days=fplan["main_days"])).strftime("%Y%m%d")
    print(f"请求列: {len(req_cols)} 列  |  warmup: {w_start} ~ {start}")

    bars_df = backend.query_bars(symbols, w_start, end, columns=req_cols)
    if bars_df.empty:
        return _err("区间内无行情数据")
    derive_fields(bars_df)
    ensure_pseudo_columns(bars_df, fplan["needs"], "main", backend=backend, benchmark=benchmark)

    collapse = [n for n in factor_names if ops.collapse_kind(library[n]["expr"])]
    panel = [n for n in factor_names if n not in collapse]
    for nn, ns in nodes.items():
        if nn not in factor_names and ops.collapse_kind(ns["expr"]):
            return _err(f"因子 {nn} 是坍缩因子（市场广度），factor_eval 不支持嵌套坍缩，请独立评估")

    factor_df = (compute_factors(panel, bars_df, library) if panel
                 else pd.DataFrame(index=bars_df.index))
    for name in collapse:
        daily = compute_breadth(name, backend, library, start, end, benchmark=benchmark)
        if daily.empty:
            print(f"警告: 坍缩因子 {name} 无广度数据", file=sys.stderr)
        factor_df[name] = factor_df.index.get_level_values("trade_date").map(daily)
        print(f"  坍缩因子 {name}: 全市场广度口径（compute_breadth，引擎同源）")

    eval_names = list(factor_names)
    if model_spec is not None:
        edf = bars_df.copy()
        for c in model_spec.features:
            edf[c] = factor_df[c]
        ml_runtime.materialize_predictions(edf, [model_spec])
        factor_df[model_spec.column] = edf[model_spec.column]
        eval_names.append(model_spec.column)
    if pit_members:
        factor_df = apply_pit_membership(factor_df, pit_members)
        print(f"PIT 成分过滤后: {len(factor_df)} 行")
    dts = factor_df.index.get_level_values("trade_date")
    factor_df = factor_df.loc[(dts >= start) & (dts <= end)]
    if factor_df.empty:
        return _err("窗口内无有效因子数据")

    close_hfq = bars_df["close_hfq"]
    open_hfq = bars_df["open_hfq"] if exec_price == "next-open" else None
    fwd_ret = _forward_returns(close_hfq, forward, open_hfq)
    warnings.filterwarnings("ignore", category=RuntimeWarning)
    cset, fmt = set(collapse), _fmt_number

    if decay:
        _section(f"IC 衰减曲线（前瞻: {horizons}）")
        hdr = (f"  {'前瞻':>6s}  {'IC':>8s}  {'IC IR':>7s}  {'IC Win':>7s}  "
               f"{'RankIC':>8s}  {'RankIR':>7s}  {'Win':>7s}  {'n'}")
        for name in eval_names:
            print(f"\n  {name}:")
            if name in cset:
                print("    坍缩因子不做截面 IC（时序含义，见 docs §16.5）")
                continue
            df_d = calc_ic_decay(factor_df[name], close_hfq, horizons, open_hfq=open_hfq)
            print(hdr + "\n  " + "-" * (len(hdr) - 2))
            for h in horizons:
                r = df_d.loc[h]
                print(f"  {h:>6d}  {fmt(r['ic_mean']):>8s}  {fmt(r['ic_ir']):>7s}  "
                      f"{fmt(r['ic_win']):>7s}  {fmt(r['rank_ic_mean']):>8s}  "
                      f"{fmt(r['rank_ic_ir']):>7s}  {fmt(r['rank_ic_win']):>7s}  "
                      f"({int(r['n_days'])}d)")
            f_r, l_r = df_d.loc[horizons[0], "rank_ic_mean"], df_d.loc[horizons[-1], "rank_ic_mean"]
            if not pd.isna(f_r) and not pd.isna(l_r):
                tr = "↘ 衰减" if abs(l_r) < abs(f_r) else "↗ 增强"
                print(f"    趋势: RankIC {f_r:.4f}({horizons[0]}d)→{l_r:.4f}({horizons[-1]}d) {tr}")
    else:
        _section("IC 汇总")
        for name in eval_names:
            if name in cset:
                print(f"  {name:<20s}  坍缩因子不做截面 IC（时序含义，见 docs §16.5）")
                continue
            ic, ric = calc_ic(factor_df[name], fwd_ret)
            p, s = summarize_ic(ic), summarize_ic(ric)
            print(f"  {name:<20s}  IC={fmt(p['ic_mean']):>8s}  IR={fmt(p['icir']):>7s}  "
                  f"Win={fmt(p['ic_positive_ratio']):>7s}  |  RankIC={fmt(s['ic_mean']):>8s}  "
                  f"RankIR={fmt(s['icir']):>7s}  ({p['n_days']}d)")

    _section(f"分层回测（{n_quantiles} 档，{forward}d 前瞻）")
    for name in eval_names:
        if name in cset:
            print(f"  {name}: 坍缩因子不做截面分层评估（时序含义，见 docs §16.5）")
            continue
        layers = calc_layered_returns(factor_df[name], fwd_ret, n_quantiles=n_quantiles)
        if not layers:
            print(f"  {name}: 无数据")
            continue
        print(f"  {name}:")
        for q, cum in sorted(layers.items()):
            print(f"    Q{q} (第{q}档): 累计={fmt(cum.iloc[-1] - 1 if len(cum) else np.nan):>8s}"
                  f"  ({len(cum)}d)")
        q_max, q_min = max(layers), min(layers)
        if q_max != q_min and len(layers[q_max]) and len(layers[q_min]):
            print(f"    多空 (Q{q_max}-Q{q_min}): "
                  f"{fmt(layers[q_max].iloc[-1] - layers[q_min].iloc[-1]):>8s}")

    _section("因子相关性矩阵（截面 Pearson 均值）")
    cnames = [n for n in eval_names if n not in cset]
    if len(cnames) >= 2:
        cmat = calc_factor_corr(factor_df[cnames])
        if not cmat.empty:
            print("          " + "  ".join(f"{n:>8s}" for n in cmat.columns))
            for rn in cmat.index:
                print(f"  {rn:<8s}  " + "  ".join(fmt(cmat.loc[rn, c]) for c in cmat.columns))
        else:
            print("  数据不足，无法计算")
    else:
        kind = "非坍缩因子" if len(cnames) < len(eval_names) else "因子"
        print(f"  需要 ≥ 2 个{kind}才能计算相关性矩阵")
    print()
    return 0
