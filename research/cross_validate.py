"""Cross-Validation — 回测结果交叉验证（交易行为 / 异常 / 小资金磨损）。"""

import json
from collections import Counter

import duckdb
import pandas as pd

from btcore import database
from btcore.constants import COMMISSION_RATE, MIN_COMMISSION, STAMP_TAX_RATE
from btcore.match import conditions as condition_registry
from btcore.ml import conditions as ml_conditions
from research.cli_common import latest_run_id

_ENGINE_TRIGGERS = {"MANUAL", "TARGET", "CORPORATE"}


def _expected_triggers() -> set[str]:
    """预期 trigger = 引擎固定集 ∪ 条件单注册表（含 ML_EXIT）。"""
    ml_conditions.register()
    return _ENGINE_TRIGGERS | condition_registry.registered_condition_types()


def _ledger_capital(conn: duckdb.DuckDBPyConnection) -> float | None:
    try:
        row = conn.execute(
            "SELECT value FROM ledger_meta WHERE key = 'initial_capital'"
        ).fetchone()
        val = float(row[0]) if row and row[0] else 0.0
    except (duckdb.Error, TypeError, ValueError):
        return None
    return val if val > 0 else None


def load_backtest(db_path: str, run_id: int | None = None) -> tuple:
    """只读加载回测结果，返回 (trades_df, daily_df, stats_dict, config, run)。"""
    conn = database.connect_result_db(db_path, read_only=True)
    try:
        ledger_cap = _ledger_capital(conn)
        if run_id is None:
            try:
                run_id = latest_run_id(conn)
            except duckdb.CatalogException:
                run_id = None
            if run_id is None:
                raise ValueError(
                    "账本库尚无衍生 run（请先执行 live signal）"
                    if ledger_cap is not None else "No runs found in database"
                )
        run_df = conn.execute("SELECT * FROM runs WHERE run_id = ?", [run_id]).df()
        if run_df.empty:
            raise ValueError(f"Run {run_id} not found")
        run = run_df.iloc[0].to_dict()
        daily, trades, stats = database.read_run_data(conn, run_id)
        cfg_raw = run.get("config_json")
        config = json.loads(cfg_raw) if isinstance(cfg_raw, str) and cfg_raw else {}
        if ledger_cap is not None:
            config["initial_capital"] = ledger_cap
        return trades, daily, stats or {}, config, run
    finally:
        conn.close()


def _min_commission_overhead(n_buys: int, capital: float, min_commission: float) -> float:
    return (n_buys * min_commission) / capital if capital > 0 else 0.0


def _summarize_sell_triggers(trades: pd.DataFrame, stats: dict | None = None):
    """卖出按 trigger 汇总；优先用 round_trip.trip_detail 已实现盈亏口径。"""
    sells = trades[trades["side"] == "SELL"]
    if sells.empty:
        return None, ""
    trips = ((stats or {}).get("round_trip") or {}).get("trip_detail") or []
    if trips and {"sell_trigger", "pnl"} <= set((tdf := pd.DataFrame(trips)).columns):
        return (
            tdf.groupby("sell_trigger").agg(
                count=("pnl", "count"), total_pnl=("pnl", "sum"),
                avg_pnl=("pnl", "mean"), win_rate=("pnl", lambda s: float((s > 0).mean())),
            ),
            "已实现盈亏口径 (stats_json.round_trip.trip_detail 按 sell_trigger 聚合)",
        )
    return (
        sells.groupby("trigger").agg(
            count=("turnover", "count"), avg_amount=("turnover", "mean"),
            net_proceeds=("net_amount", "sum"),
        ),
        "net_proceeds 为卖出成交净额（非盈亏）；无 stats_json.round_trip",
    )


def validate_trades(
    trades: pd.DataFrame, config: dict, strategy_name: str = "",
    capital: float = 0, stats: dict | None = None,
) -> tuple[list[str], list[str]]:
    """验证交易记录与策略设计的一致性，返回 (issues, notes)。"""
    issues: list[str] = []
    notes: list[str] = []
    exec_t = trades[trades["side"].isin(["BUY", "SELL"])]
    buys = trades[trades["side"] == "BUY"]
    n_buys, n_sells = len(buys), int((trades["side"] == "SELL").sum())
    n_days = int(trades["date"].nunique())
    cc, cs = float(trades["commission"].sum()), float(trades["stamp_tax"].sum())
    ct, csl = float(trades["transfer_fee"].sum()), float(trades["slippage_amount"].sum())
    total_costs = cc + cs + ct + csl

    notes += [
        f"交易天数: {n_days}, 总成交: {len(exec_t)} 笔",
        f"买入 {n_buys} 笔, 卖出 {n_sells} 笔, 涉及 {trades['symbol'].nunique()} 只票",
        f"总成交额: {trades['turnover'].sum():,.0f} 元",
        f"总费用: {total_costs:,.1f} 元 (佣金 {cc:,.1f}, 印花税 {cs:,.1f}, "
        f"过户费 {ct:,.1f}, 滑点 {csl:,.1f})",
    ]
    tdist = Counter(trades["trigger"].dropna())
    notes.append(f"触发类型分布: {dict(tdist)}")
    if unexpected := set(tdist) - _expected_triggers():
        notes.append(f"非内置触发类型（自定义 handler，按 INFO 处理）: {sorted(unexpected)}")
    if n_buys > 0 and n_sells > 0:
        r = n_sells / n_buys
        if r > 3:
            issues.append(f"HIGH_SELL_RATIO: 卖出/买入比 = {r:.1f} (预期 ~1.0)")
        elif r < 0.3:
            issues.append(f"LOW_SELL_RATIO: 卖出/买入比 = {r:.1f}")
    if not exec_t.empty:
        sides = exec_t.groupby(["date", "symbol"])["side"].agg(set)
        conf = sides[sides.apply(lambda s: {"BUY", "SELL"} <= s)].reset_index()
        if not conf.empty:
            issues.append(f"SAME_DAY_CONFLICT: {len(conf)} 个同日买卖冲突: "
                          f"{conf[['date', 'symbol']].to_dict('records')[:5]}")
    if n_corp := int((trades["trigger"] == "CORPORATE").sum()):
        notes.append(f"CORPORATE: {n_corp} 笔公司行为（分红/送转）")

    min_c = float(config.get("min_commission", MIN_COMMISSION))
    stamp = float(config.get("stamp_tax_rate", STAMP_TAX_RATE))
    capital = capital or config.get("initial_capital", 0) or 1_000_000
    if capital > 0:
        cr = total_costs / capital
        oh = _min_commission_overhead(n_buys, capital, min_c)
        var = 0.03 if capital <= 50_000 else (0.01 if capital <= 500_000 else 0.005)
        thr = oh * 2 + stamp + var
        notes.append(f"交易磨损/资金比: {cr:.4%} (阈值 {thr:.2%}, 最低佣金开销 {oh:.2%})")
        if cr > thr:
            (notes if capital <= 50_000 else issues).append(
                f"HIGH_COST_RATIO: 交易磨损 {cr:.2%} > 阈值 {thr:.2%}"
            )
    if not buys.empty:
        notes.append(f"买入均值: {buys['turnover'].mean():,.0f} 元, "
                     f"最小: {buys['turnover'].min():,.0f} 元")
        rate = float(config.get("commission_rate", COMMISSION_RATE))
        small = buys[buys["turnover"] * rate < min_c]
        if not small.empty:
            pct = len(small) / n_buys
            notes.append(f"小单买入: {len(small)}/{n_buys} ({pct:.1%}) 触发最低佣金 {min_c:g} 元")
            if capital >= 100_000 and pct > 0.5:
                issues.append(f"TOO_MANY_SMALL_TRADES: {pct:.1%} 的买入触发最低佣金")

    sell_df, sell_note = _summarize_sell_triggers(trades, stats)
    if sell_df is not None:
        notes.append(f"卖出分类统计（{sell_note}）:\n{sell_df.to_string()}")
    avg = len(exec_t) / n_days if n_days > 0 else 0.0
    notes.append(f"日均交易: {avg:.1f} 笔")
    if avg > 10:
        issues.append(f"HIGH_FREQ: 日均交易 {avg:.1f} 笔（过高）")
    return issues, notes


def validate_daily(daily: pd.DataFrame, config: dict) -> tuple[list[str], list[str]]:
    """验证每日账户数据，返回 (issues, notes)。"""
    issues: list[str] = []
    notes: list[str] = []
    if daily.empty:
        return issues, notes
    cap = config.get("initial_capital", 0) or 1_000_000
    v0, v1 = float(daily.iloc[0]["total_value"]), float(daily.iloc[-1]["total_value"])
    if abs(v0 - cap) > 1:
        notes.append(f"期初权益: {v0:,.0f} (设定 {cap:,.0f})")
    notes.append(f"终期权益: {v1:,.0f}, 总收益: {v1 - cap:,.0f} ({(v1 - cap) / cap:.2%})")
    if (n_neg := int((daily["cash"] < -0.01).sum())) > 0:
        issues.append(f"NEGATIVE_CASH: {n_neg} 天现金为负")
    max_h, max_p = daily["n_holdings"].max(), config.get("max_positions", 999)
    notes.append(f"最大持仓数: {max_h} (上限 {max_p})")
    if max_h > max_p:
        issues.append(f"MAX_POS_EXCEEDED: 最大持仓 {max_h} > 上限 {max_p}")
    return issues, notes
