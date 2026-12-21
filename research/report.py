"""单文件 HTML 回测报告生成器（纯 Python + 内联 SVG，离线可读）。"""

import html
from pathlib import Path

import numpy as np
import pandas as pd

from btcore import database, stats
from btcore.generic_sql import connect_market_db

_PALETTE = ["#2563eb", "#dc2626", "#16a34a", "#d97706", "#7c3aed", "#0891b2"]
_STOCK_NAME_CACHE: dict[str, str] = {}
_STOCK_NAMES_LOADED = False
_MONEY_COLS = {"price", "turnover", "commission", "stamp_tax", "transfer_fee", "slippage_amount"}
_PAGE = (
    '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><title>{title}</title><style>'
    'body{{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;margin:0 auto;'
    'max-width:980px;padding:24px;color:#111827}}h1{{font-size:22px;'
    'border-bottom:2px solid #2563eb;padding-bottom:8px}}h2{{font-size:17px;margin-top:32px;'
    'border-left:4px solid #2563eb;padding-left:8px}}table{{border-collapse:collapse;width:100%;'
    'font-size:13px;margin-top:8px}}th,td{{border:1px solid #e5e7eb;padding:5px 8px;'
    'text-align:right}}th{{background:#f3f4f6}}td:first-child,th:first-child{{text-align:left}}'
    '.meta{{color:#6b7280;font-size:13px}}.empty{{color:#9ca3af;font-size:13px}}'
    '.up{{color:#dc2626}}.down{{color:#16a34a}}'
    'svg{{width:100%;height:auto}}</style></head><body>{body}</body></html>'
)
_F = {
    "p": lambda v: f"{float(v) * 100:.2f}%",
    "n": lambda v: f"{float(v):,.2f}",
    "r": lambda v: f"{float(v):.2f}",
    "i": lambda v: v if isinstance(v, str) else f"{int(v)}",
}


def _spec(raw: list[tuple[str, str, str]]) -> list[tuple[str, str, object]]:
    return [(lbl, key, _F[code]) for lbl, key, code in raw]


_CORE_SPEC = _spec([
    ("总收益率", "total_return", "p"), ("年化收益率", "annualized_return", "p"),
    ("年化波动率", "annualized_volatility", "p"), ("夏普比率", "sharpe", "r"),
    ("Sortino 比率", "sortino", "r"), ("Calmar 比率", "calmar", "r"),
    ("最大回撤", "max_drawdown", "p"), ("最大回撤修复天数", "max_drawdown_recovery_days", "i"),
    ("日胜率", "win_rate", "p"), ("回测天数", "total_days", "i"), ("成交笔数", "trade_count", "i"),
    ("区间换手率", "turnover_rate", "r"), ("平均持仓数", "avg_positions", "r"),
])
_FRICTION_SPEC = _spec([
    ("总交易成本", "total_cost", "n"), ("单笔平均成本", "cost_per_trade", "n"),
    ("双边综合磨损率", "cost_pct_of_turnover", "p"), ("年化磨损拖累", "annualized_cost_drag", "p"),
    ("成本占盈利交易利润比", "cost_pct_of_gross_profit", "p"),
    ("无摩擦对照收益率", "no_cost_total_return", "p"), ("滑点占成本比", "slippage_share", "p"),
])
_COST_SPEC = _spec([
    ("买入佣金", "buy_commission", "n"), ("卖出佣金", "sell_commission", "n"),
    ("印花税", "stamp_tax", "n"), ("过户费", "transfer_fee", "n"), ("滑点金额", "slippage", "n"),
])
_COMPLEXITY_SPEC = _spec([
    ("最大同时持仓数", "max_positions", "i"), ("日均成交笔数", "avg_trades_per_day", "r"),
    ("有成交日日均笔数", "avg_trades_per_active_day", "r"),
    ("单日最大成交笔数", "max_trades_per_day", "i"), ("有成交天数占比", "active_day_ratio", "p"),
    ("单笔买入金额均值", "avg_buy_amount", "n"), ("单笔买入金额最小值", "min_buy_amount", "n"),
    ("单票平均市值", "avg_position_value", "n"),
])
_ROUND_TRIP_SPEC = _spec([
    ("已完成往返次数", "total_round_trips", "i"), ("期末未平仓笔数", "open_positions", "i"),
    ("已实现盈亏", "total_realized_pnl", "n"), ("未实现盈亏", "total_unrealized_pnl", "n"),
    ("盈利次数", "win_count", "i"), ("亏损次数", "loss_count", "i"),
    ("盈亏次数比", "win_loss_ratio", "r"), ("已实现分红", "total_dividend_received", "n"),
    ("分红合计（含期末未平仓 lot）", "total_dividend_accrued", "n"),
    ("平均单笔盈亏", "avg_pnl", "n"), ("平均持有天数", "avg_holding_days", "r"),
])
_BENCH_SPEC = _spec([
    ("策略收益率", "strategy_total_return", "p"), ("基准收益率", "benchmark_total_return", "p"),
    ("基准年化收益率", "benchmark_annual_return", "p"),
    ("基准最大回撤", "benchmark_max_drawdown", "p"),
    ("Alpha", "alpha", "p"), ("Beta", "beta", "r"),
    ("信息比率", "information_ratio", "r"), ("跟踪误差", "tracking_error", "p"),
])
_COMPARE_SPEC = _spec([
    ("总收益率", "total_return", "p"), ("年化收益率", "annualized_return", "p"),
    ("夏普比率", "sharpe", "r"), ("最大回撤", "max_drawdown", "p"), ("Calmar 比率", "calmar", "r"),
    ("日胜率", "win_rate", "p"), ("成交笔数", "trade_count", "i"),
    ("区间换手率", "turnover_rate", "r"), ("总交易成本", "trading_friction.total_cost", "n"),
    ("年化磨损拖累", "trading_friction.annualized_cost_drag", "p"),
    ("单日最大成交笔数", "management_complexity.max_trades_per_day", "i"),
])


def _load_stock_names() -> dict[str, str]:
    global _STOCK_NAMES_LOADED
    if _STOCK_NAMES_LOADED:
        return _STOCK_NAME_CACHE
    try:
        from adapters.tushare import get_default_db_path
        mdb = get_default_db_path()
    except (ImportError, AttributeError):
        mdb = None
    if mdb:
        try:
            conn = connect_market_db(mdb)
            try:
                for t in ("stock_basic", "index_basic"):
                    sql = f"SELECT ts_code, name FROM {t}"
                    _STOCK_NAME_CACHE.update(conn.execute(sql).fetchall())
            finally:
                conn.close()
        except Exception:
            pass
    _STOCK_NAMES_LOADED = True
    return _STOCK_NAME_CACHE


def _stock_name(code: str) -> str:
    return f"{n}({code})" if (n := _load_stock_names().get(code)) else code


def load_runs(db_path: str, run_ids: list[int] | None = None) -> list[dict]:
    """只读加载结果库 run 列表；stats_json 缺失时现场重算。"""
    conn = database.connect_result_db(db_path, read_only=True)
    try:
        rdf = database.read_runs(conn)
        rdf = rdf[rdf["run_id"].isin(run_ids)] if run_ids else rdf
        runs = []
        for meta in rdf.to_dict("records"):
            adf, tdf, st = database.read_run_data(conn, meta["run_id"])
            bn = st.pop("benchmark_nav", None) if isinstance(st, dict) else None
            bc = st.pop("benchmark_code", None) if isinstance(st, dict) else None
            st = stats.calculate_statistics(adf, tdf) if st is None and not adf.empty else st
            runs.append({"meta": meta, "account_daily": adf, "trade_log": tdf,
                         "statistics": st or {}, "benchmark_nav": bn, "benchmark_code": bc})
        return runs
    finally:
        conn.close()


def _svg_line_chart(series, x_labels=None, width=920, height=300,
                    pct=False, fill=False, baseline=None) -> str:
    series = [(n, v, c) for n, v, c in series if len(v) >= 2]
    if not series:
        return '<p class="empty">数据不足，无法绘图</p>'
    ml, mr, mt, mb = 64.0, 16.0, 20.0, 36.0
    pw, ph = width - ml - mr, height - mt - mb
    all_v = [v for _, vs, _ in series for v in vs] + ([baseline] if baseline is not None else [])
    vmin, vmax = min(all_v), max(all_v)
    pad = (vmax - vmin) * 0.05 or 0.01
    vmin, vmax = vmin - pad, vmax + pad
    y_of = lambda v: mt + (vmax - v) / (vmax - vmin) * ph  # noqa: E731
    x_of = lambda i, n: ml + i / (n - 1) * pw  # noqa: E731
    p = [f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg">']
    for k in range(5):
        v = vmin + (vmax - vmin) * k / 4
        y, lbl = y_of(v), (f"{v * 100:.1f}%" if pct else f"{v:,.2f}")
        p.append(f'<line x1="{ml}" y1="{y:.1f}" x2="{width - mr}" y2="{y:.1f}" stroke="#e5e7eb"/>'
                 f'<text x="{ml - 6}" y="{y + 4:.1f}" text-anchor="end" '
                 f'font-size="11" fill="#6b7280">{lbl}</text>')
    if x_labels and len(x_labels) >= 2:
        nl = len(x_labels)
        p += [f'<text x="{x_of(i := round(k * (nl - 1) / 4), nl):.1f}" y="{height - 10}" '
              f'text-anchor="middle" font-size="11" fill="#6b7280">'
              f'{html.escape(str(x_labels[i]))}</text>' for k in range(5)]
    if baseline is not None and vmin < baseline < vmax:
        p.append(f'<line x1="{ml}" y1="{y_of(baseline):.1f}" x2="{width - mr}" '
                 f'y2="{y_of(baseline):.1f}" stroke="#9ca3af" stroke-dasharray="4 3"/>')
    for _, vals, color in series:
        n = len(vals)
        pts = " ".join(f"{x_of(i, n):.1f},{y_of(v):.1f}" for i, v in enumerate(vals))
        if fill:
            yb = y_of(baseline) if baseline is not None else mt + ph
            p.append(f'<polygon points="{x_of(0, n):.1f},{yb:.1f} {pts} '
                     f'{x_of(n - 1, n):.1f},{yb:.1f}" fill="{color}" fill-opacity="0.15"/>')
        p.append(f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="1.6"/>')
    tw, lx, ly = len(series) * 120, (width - len(series) * 120) / 2, mt + 2
    p.append(f'<rect x="{lx - 4}" y="{ly}" width="{tw + 8}" height="22" '
             'fill="#fff" fill-opacity="0.85" rx="3"/>')
    p += [f'<rect x="{lx + k * 120}" y="{ly + 6}" width="10" height="10" fill="{c}"/>'
          f'<text x="{lx + k * 120 + 14}" y="{ly + 15}" font-size="11" fill="#374151">'
          f'{html.escape(str(n))}</text>' for k, (n, _, c) in enumerate(series)]
    return "".join(p) + "</svg>"


def _tbl(headers: list[str], rows: list[list[str]], empty: str = "无数据") -> str:
    if not rows:
        return f'<p class="empty">{empty}</p>'
    th = "".join(f"<th>{html.escape(str(h))}</th>" for h in headers)
    tr = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><tr>{th}</tr>{tr}</table>"


def _mtbl(spec: list, st: dict) -> str:
    rows = [[html.escape(lbl), fn(st[k])] for lbl, k, fn in spec if k in st]
    return _tbl(["指标", "值"], rows)


def _nav_series(adf: pd.DataFrame) -> tuple[list[str], list[float]]:
    return [str(d) for d in adf["date"]], (adf["total_value"] / adf["initial_capital"]).tolist()


def _trade_table(tdf: pd.DataFrame) -> str:
    if tdf.empty:
        return '<p class="empty">无成交记录</p>'
    cols = [c for c in ("date", "symbol", "side", "trigger", "price", "shares", "turnover",
                        "commission", "stamp_tax", "transfer_fee", "slippage_amount", "reason")
            if c in tdf.columns]
    rows = [[html.escape(_stock_name(str(v))) if c == "symbol"
             else _F["n"](v) if c in _MONEY_COLS else html.escape(str(v))
             for c, v in zip(cols, r)] for r in tdf[cols].itertuples(index=False)]
    return _tbl([_stock_name(c) if c == "symbol" else c for c in cols], rows, "无成交记录")


def generate_report(result: dict, out_path: str, title: str | None = None) -> None:
    """engine.run() 结果 dict -> 单文件 HTML 报告。"""
    st, adf, tdf = result["statistics"], result["account_daily"], result["trade_log"]
    title = title or f"回测报告 {st.get('start_date', '')} ~ {st.get('end_date', '')}"
    meta = (f"初始资金 {_F['n'](st.get('initial_capital', 0))} · "
            f"期末市值 {_F['n'](st.get('final_value', 0))} · 成交 {st.get('trade_count', 0)} 笔")
    dates, nav = _nav_series(adf)
    arr = np.asarray(nav, float)
    dd = (arr / np.maximum.accumulate(arr) - 1.0).tolist()
    core = dict(st)
    if st.get("max_dd_unrecovered"):
        core["max_drawdown_recovery_days"] = (
            f"未修复（距结束 {int(st['max_drawdown_recovery_days'])} 日）"
        )
    bm_lbl = _stock_name(bc) if (bc := result.get("benchmark_code")) else "基准"
    nav_s = [("策略净值", nav, _PALETTE[0])]
    if (bm_nav := result.get("benchmark_nav")) and len(bm_nav) == len(dates):
        nav_s.append((bm_lbl, bm_nav, "#9ca3af"))
    monthly = "".join(
        f'<tr><td>{html.escape(str(k))}</td><td class="'
        f'{"up" if float(v) > 0 else "down" if float(v) < 0 else ""}">{_F["p"](v)}</td></tr>'
        for k, v in st.get("monthly_returns", {}).items()
    )
    monthly_html = (f"<table><tr><th>月份</th><th>收益</th></tr>{monthly}</table>"
                    if monthly else '<p class="empty">无数据</p>')
    sell_rows = [[html.escape(t), d["count"], _F["n"](d["total_pnl"]), _F["n"](d["avg_pnl"]),
                  _F["p"](d["win_rate"]), f"{d['avg_holding_days']:.1f}"]
                 for t, d in sorted((st.get("sell_source") or {}).items(),
                                    key=lambda kv: abs(kv[1]["total_pnl"]), reverse=True)]
    sym_top = sorted((st.get("symbol_contribution") or {}).items(),
                     key=lambda kv: abs(kv[1]["total_contribution"]), reverse=True)[:10]
    contrib = [[html.escape(_stock_name(s)), _F["n"](d["realized_pnl"]),
                _F["n"](d["unrealized_pnl"]), _F["n"](d["dividend_received"]),
                _F["n"](d["total_contribution"])] for s, d in sym_top]
    bench = st.get("benchmark_compare", {})
    body = "".join([
        f'<h1>{html.escape(title)}</h1><p class="meta">{html.escape(meta)}</p>',
        "<h2>核心指标</h2>", _mtbl(_CORE_SPEC, core),
        "<h2>净值曲线</h2>", _svg_line_chart(nav_s, dates, baseline=1.0),
        "<h2>回撤曲线</h2>",
        _svg_line_chart([("回撤", dd, _PALETTE[1])], dates, pct=True, fill=True, baseline=0.0),
        "<h2>月度收益</h2>", monthly_html,
        f"<h2>基准对比 — {bm_lbl}</h2>",
        _mtbl(_BENCH_SPEC, bench) if bench else '<p class="empty">无基准数据</p>',
        "<h2>交易磨损</h2>", _mtbl(_FRICTION_SPEC, st.get("trading_friction", {})),
        _mtbl(_COST_SPEC, st.get("cost_breakdown", {})),
        "<h2>持仓管理复杂度</h2>", _mtbl(_COMPLEXITY_SPEC, st.get("management_complexity", {})),
        "<h2>往返交易汇总</h2>",
        _mtbl(_ROUND_TRIP_SPEC, st.get("round_trip", {}).get("summary", {})),
        "<h2>卖出来源归因</h2>",
        _tbl(["卖出来源", "次数", "总盈亏", "平均盈亏", "胜率", "平均持仓天数"], sell_rows),
        "<h2>个股盈亏贡献 Top10</h2>",
        _tbl(["股票", "已实现盈亏", "未实现盈亏", "分红", "总贡献"], contrib),
        "<h2>成交明细</h2>", _trade_table(tdf),
    ])
    Path(out_path).write_text(_PAGE.format(title=html.escape(title), body=body), encoding="utf-8")


def generate_report_from_db(db_path: str, out_path: str, run_id: int | None = None) -> None:
    """从结果库离线生成单 run 报告；run_id 缺省取最新。"""
    runs = load_runs(db_path, [run_id] if run_id else None)
    if not runs:
        raise ValueError(f"结果库 {db_path} 中没有可用 run")
    m = (run := runs[-1])["meta"]
    generate_report(run, out_path, title=(
        f"回测报告 {m.get('strategy', '')} {m.get('start_date', '')} ~ "
        f"{m.get('end_date', '')} (run {m['run_id']})"
    ))


def _run_label(run: dict) -> str:
    return f"run{run['meta']['run_id']} {run['meta'].get('strategy', '')}"


def _dig(d: dict, dotted: str):
    cur = d
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def build_compare_table(runs: list[dict]) -> tuple[list[str], list[list[str]]]:
    """多 run 关键指标对比表（CLI 与 HTML 共用）。"""
    header = ["指标"] + [_run_label(r) for r in runs]
    rows = [[lbl] + [fn(v) if (v := _dig(r["statistics"], k)) is not None else "-" for r in runs]
            for lbl, k, fn in _COMPARE_SPEC]
    return header, rows


def generate_compare_report(db_path: str, out_path: str, run_ids: list[int] | None = None) -> None:
    """多 run 对比 HTML：元信息表 + 指标对比表 + 归一化净值叠加曲线。"""
    runs = load_runs(db_path, run_ids)
    if len(runs) < 2:
        raise ValueError("对比至少需要 2 个 run")
    meta_rows = [[m["run_id"], html.escape(str(m.get("strategy", ""))),
                  f"{m.get('start_date', '')} ~ {m.get('end_date', '')}",
                  _F["n"](m.get("initial_capital", 0)),
                  html.escape(str(m.get("status", ""))), html.escape(str(m.get("created_at", "")))]
                 for m in (r["meta"] for r in runs)]
    header, rows = build_compare_table(runs)
    series, longest = [], []
    for k, run in enumerate(runs):
        dates, nav = _nav_series(run["account_daily"])
        longest = dates if len(dates) > len(longest) else longest
        series.append((_run_label(run), nav, _PALETTE[k % len(_PALETTE)]))
    body = "".join([
        "<h1>多 run 对比报告</h1><h2>Runs</h2>",
        _tbl(["run_id", "策略", "区间", "初始资金", "状态", "创建时间"], meta_rows),
        "<h2>关键指标对比</h2>", _tbl(header, [[html.escape(str(c)) for c in r] for r in rows]),
        "<h2>归一化净值对比</h2>", _svg_line_chart(series, longest, baseline=1.0),
    ])
    Path(out_path).write_text(_PAGE.format(title="多 run 对比报告", body=body), encoding="utf-8")
