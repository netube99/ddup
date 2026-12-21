"""Board-pool factor evaluation CLI (IC / layered returns / decay)."""
import argparse
import sys
import warnings

import pandas as pd

from btcore.factors import ops
from btcore.factors import plan as factor_plan
from btcore.factors.library import compute_breadth, compute_factors, load_library, resolve_closure
from btcore.factors.plan import derive_fields, ensure_pseudo_columns
from research import cli_common
from research import factor_eval as fe

_POOLS = ("all", "main", "main500", "main1000")
_BASE_COLS = {"open", "high", "low", "close", "adj_factor", "pre_close", "total_mv"}

def _print_section(title: str) -> None: print(f"\n{'=' * 60}\n  {title}\n{'=' * 60}")
def _pool_mask(index: pd.Index, pool: str, bars_df: pd.DataFrame) -> pd.Series:
    if pool == "all":
        return pd.Series(True, index=index)
    if pool == "main":
        syms = index.get_level_values("symbol")
        return pd.Series([not (s.endswith(".BJ") or s.split(".")[0].startswith(
            ("688", "300", "301"))) for s in syms], index=index)
    rk = bars_df["log_mktcap"].groupby("trade_date").rank(ascending=False, method="first")
    return pd.Series(rk.reindex(index) <= int(pool.removeprefix("main")), index=index)
def _parse_horizons(raw: str | None) -> list[int] | None:
    if raw is None:
        return None
    try:
        hs = [int(h.strip()) for h in raw.split(",") if h.strip()]
    except ValueError:
        raise ValueError("--decay 需为逗号分隔的天数（如 5,10,20）") from None
    if not hs or any(h <= 0 for h in hs):
        raise ValueError("--decay 前瞻天数需为正整数")
    return hs

def main() -> int:
    p = argparse.ArgumentParser(description="主板池因子评估")
    p.add_argument("factors")
    for flag, kw in (
        ("--start", {"required": True}), ("--end", {"required": True}),
        ("--pool", {"default": "main", "choices": _POOLS}),
        ("--forward", {"type": int, "default": 5}),
        ("--decay", {"default": None}), ("--benchmark", {"default": None}),
        ("--exec-price", {"default": "close", "choices": ["close", "next-open"]}),
    ):
        p.add_argument(flag, **kw)
    args = p.parse_args()
    try:
        horizons = _parse_horizons(args.decay)
    except ValueError as e:
        return cli_common.fail(str(e))
    names, library = [n.strip() for n in args.factors.split(",") if n.strip()], load_library()
    if bad := next((n for n in names if n not in library), None):
        return cli_common.fail(f"未知因子 '{bad}'")
    backend = cli_common.make_provider().backend
    try:
        nodes = resolve_closure(names, library)
        fplan = factor_plan.build_factor_plan(nodes, names)
        w_start = (pd.Timestamp(args.start) - pd.Timedelta(days=fplan["main_days"])).strftime(
            "%Y%m%d")
        cols = factor_plan.expand_columns(set(fplan["main_columns"]) | _BASE_COLS)
        if (bars := backend.query_bars(None, w_start, args.end, columns=cols)).empty:
            return cli_common.fail("区间内无行情数据")
        derive_fields(bars)
        ensure_pseudo_columns(bars, {**fplan["needs"], "mktcap_main": True},
                              "main", backend=backend, benchmark=args.benchmark)
        collapse = [n for n in names if ops.collapse_kind(library[n]["expr"])]
        panel_names = [n for n in names if n not in collapse]
        if nested := next((k for k, sp in nodes.items()
                           if k not in names and ops.collapse_kind(sp["expr"])), None):
            return cli_common.fail(f"因子 {nested} 是坍缩因子但被其他因子引用")
        fdf = (compute_factors(panel_names, bars, library)
               if panel_names else pd.DataFrame(index=bars.index))
        for name in collapse:
            daily = compute_breadth(name, backend, library, args.start, args.end,
                                    benchmark=args.benchmark)
            fdf[name] = fdf.index.get_level_values("trade_date").map(daily)
            print(f"  坍缩因子 {name}: 全市场广度口径")
        open_hfq = bars["open_hfq"] if args.exec_price == "next-open" else None
        fwd_ret = fe._forward_returns(bars["close_hfq"], args.forward, open_hfq=open_hfq)
        dts = fdf.index.get_level_values("trade_date")
        fdf, fwd_ret = fdf.loc[k := (dts >= args.start) & (dts <= args.end)], fwd_ret[k]
        if fdf.empty:
            return cli_common.fail("窗口内无有效因子数据")
        print(f"因子: {', '.join(names)} | {args.start}~{args.end} | "
              f"前瞻: {args.forward}d | 口径: {args.exec_price}")
        warnings.filterwarnings("ignore", category=RuntimeWarning)
        _print_section(f"各池 RankIC / RankIR 对比（{args.forward}d）")
        hdr = f"  {'池':<10s}  {'均值股票数':>8s}  " + "  ".join(f"{n:<18s}" for n in names)
        print(hdr + "\n  " + "-" * len(hdr))
        def pool_slice(pool: str):
            m = _pool_mask(fdf.index, pool, bars)
            return m, int(m.groupby(fdf.index.get_level_values("trade_date")).sum().median())
        for pool in (pl for pl in _POOLS if pl != args.pool):
            mask, med = pool_slice(pool)
            row = [f"{s['ic_mean']:+.4f}/{s['icir']:+.3f}" for n in names
                   if (s := fe.summarize_ic(fe.calc_ic(fdf[n][mask], fwd_ret[mask])[1]))]
            print(f"  {pool:<10s}  {med:>8d}  " + "  ".join(row))
        mask, med = pool_slice(args.pool)
        pfdf, pfwd = fdf[mask], fwd_ret[mask]
        _print_section(f"指定池 {args.pool}（日均 {med} 只）— IC 汇总")
        if horizons:
            for name in names:
                ddf = fe.calc_ic_decay(pfdf[name], bars["close_hfq"], horizons, open_hfq=open_hfq)
                print(f"\n  {name}:\n  {'前瞻':>6s}  {'IC':>8s}  {'IC IR':>7s}  "
                      f"{'RankIC':>8s}  {'RankIR':>7s}  {'Win':>7s}  n")
                for h in horizons:
                    r = ddf.loc[h]
                    print(f"  {h:>6d}  " + "  ".join(fe._fmt_number(r[k]) for k in (
                        "ic_mean", "ic_ir", "rank_ic_mean", "rank_ic_ir", "rank_ic_win"))
                        + f"  ({int(r['n_days'])}d)")
        else:
            fmt = fe._fmt_number
            for name in names:
                ps, rs = (fe.summarize_ic(s) for s in fe.calc_ic(pfdf[name], pfwd))
                print(f"  {name:<20s}  IC={fmt(ps['ic_mean']):>8s}  IR={fmt(ps['icir']):>7s} | "
                      f"RankIC={fmt(rs['ic_mean']):>8s}    RankIR={fmt(rs['icir']):>7s}  "
                      f"Win={fmt(rs['ic_positive_ratio']):>7s}  ({ps['n_days']}d)")
            print(f"\n  分层回测（5 档，{args.forward}d 前瞻）")
            for name in names:
                if layers := fe.calc_layered_returns(pfdf[name], pfwd, n_quantiles=5):
                    qs = sorted(layers)
                    line = "  ".join(f"Q{q}:{layers[q].iloc[-1] - 1:+.3f}" for q in qs)
                    print(f"  {name:<20s}  {line}  |  多空 "
                          f"{layers[qs[-1]].iloc[-1] - layers[qs[0]].iloc[-1]:+.3f}")
        return 0
    except ValueError as e:
        return cli_common.fail(str(e))
    finally:
        backend.close()

if __name__ == "__main__":
    sys.exit(main())
