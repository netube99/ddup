import logging
import weakref
from bisect import bisect_right
from datetime import date, timedelta

import pandas as pd

from btcore.types import bar_get

logger = logging.getLogger(__name__)
INDEX_LOOKBACK_DAYS = 45
_INDEX_SNAPSHOT_CACHE: dict[tuple, dict[str, set[str]]] = {}


def _is_missing(value) -> bool:
    return value is None or bool(pd.isna(value))


def _backend_fn(backend, rule: str, method: str, effect: str):
    if (fn := getattr(backend, method, None)) is None:
        logger.warning("%s 已开启但 backend 未提供 %s，%s", rule, method, effect)
    return fn


def resolve_index_snapshots(backend, codes, start: str, end: str) -> dict[str, set[str]]:
    """按 [start-45d, end] 加载并缓存指数成分快照（无结果时回退全历史）。"""
    if not codes or not hasattr(backend, "get_index_members"):
        return {}
    try:
        key = (weakref.ref(backend), tuple(sorted(codes)), start, end)
    except TypeError:
        key = None
    if key is not None and (cached := _INDEX_SNAPSHOT_CACHE.get(key)) is not None:
        if key[0]() is not None:
            return cached
        del _INDEX_SNAPSHOT_CACHE[key]
    lookback = (date.fromisoformat(start) - timedelta(days=INDEX_LOOKBACK_DAYS)).strftime("%Y%m%d")
    raw = (backend.get_index_members(list(codes), lookback, end)
           or backend.get_index_members(list(codes), "19900101", end) or {})
    result = {str(d): set(v) for d, v in raw.items()}
    if key is not None:
        _INDEX_SNAPSHOT_CACHE[key] = result
    return result


def resolve_index_universe(backend, codes, start: str, end: str) -> list[str] | None:
    snaps = resolve_index_snapshots(backend, codes, start, end)
    return sorted(set().union(*snaps.values())) if snaps else None


def filter_required_columns(rules: dict) -> set[str]:
    return {"eps", "pe_ttm"} if rules.get("exclude_loss") else set()


def audit_loss_coverage(bars_df, rules: dict | None, start: str, end: str) -> None:
    """窗口内有行情行缺 eps 时汇总告警一次。"""
    if not (rules or {}).get("exclude_loss") or "eps" not in bars_df.columns:
        return
    dates = bars_df.index.get_level_values("trade_date")
    win = bars_df.loc[(dates >= start) & (dates <= end)]
    gap = win["eps"].isna() & (win["close"].notna() if "close" in win.columns else True)
    if not win.empty and gap.any():
        syms = win.index.get_level_values("symbol")[gap.to_numpy()]
        logger.warning(
            "exclude_loss: 窗口 %s~%s 内 %d 行有行情样本 eps 缺失（%d 只股票，北交所 %d 行）",
            start, end, int(gap.sum()), syms.nunique(), int(syms.str.endswith(".BJ").sum()),
        )


class StockFilter:
    """预加载 ST/次新/指数成分并在内存中按日 O(n) 过滤股票截面。"""

    def __init__(self, backend, start_date: str, rules: dict, end_date: str | None = None):
        self._backend, self._rules = backend, rules
        self._st_map: dict[str, set[str]] = {}
        self._recent_listings: set[str] = set()
        self._industry_map: dict[str, str] | None = None
        self._idx_map: dict[str, set[str]] = {}
        self._idx_dates: list[str] = []
        self._loss_col_warned = False

        if rules.get("exclude_st") and (
            fn := _backend_fn(backend, "exclude_st", "get_st_map", "ST 过滤不生效")
        ):
            st_from = (date.fromisoformat(start_date) - timedelta(days=10)).strftime("%Y%m%d") \
                if start_date else start_date
            self._st_map = fn(st_from)

        if rules.get("exclude_new_stock") and (
            fn := _backend_fn(backend, "exclude_new_stock",
                              "get_recent_listings", "次新股过滤不生效")
        ):
            cutoff = 60
            if start_date and end_date:
                try:
                    cutoff += (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days
                except ValueError:
                    pass
            self._recent_listings = fn(cutoff_days=cutoff, as_of=end_date or start_date)

        if rules.get("index_universe") and _backend_fn(
            backend, "index_universe", "get_index_members", "白名单规则不生效"
        ):
            self._idx_map = resolve_index_snapshots(
                backend, rules["index_universe"], start_date, end_date or start_date
            )
            self._idx_dates = sorted(self._idx_map)
            if not self._idx_map:
                logger.warning("index_universe=%s 无成分数据，白名单规则不生效",
                               rules["index_universe"])

    def _index_members_at(self, date_str: str) -> set[str] | None:
        if not self._idx_dates:
            return None
        return self._idx_map[self._idx_dates[max(bisect_right(self._idx_dates, date_str) - 1, 0)]]

    def filter(self, bars: dict, date_str: str) -> dict:
        r = self._rules
        boards, industries = set(r.get("exclude_boards", [])), set(r.get("exclude_industries", []))
        min_px, ex_loss = r.get("min_price", 0.0), r.get("exclude_loss", False)
        ex_st, ex_new = r.get("exclude_st", False), r.get("exclude_new_stock", False)
        idx_members, st_set = self._index_members_at(date_str), self._st_map.get(date_str, set())
        if industries and self._industry_map is None:
            fn = _backend_fn(self._backend, "exclude_industries",
                             "get_stock_industries", "行业过滤不生效")
            self._industry_map = fn(list(bars)) if fn else {}
        ind_map, out = self._industry_map or {}, {}
        for sym, bar in bars.items():
            if ((ex_st and sym in st_set) or (ex_new and sym in self._recent_listings)
                    or (boards and _get_board(sym) in boards)
                    or (industries and ind_map.get(sym) in industries)
                    or (idx_members is not None and sym not in idx_members)
                    or (min_px > 0 and bar_get(bar, "close", 0.0) < min_px)):
                continue
            if ex_loss:
                eps, pe = bar_get(bar, "eps"), bar_get(bar, "pe_ttm")
                if not self._loss_col_warned:
                    self._loss_col_warned = True
                    self._warn_loss_columns(eps, pe)
                if (not _is_missing(eps) and eps < 0) or (
                    _is_missing(eps) and not _is_missing(pe) and pe <= 0
                ):
                    continue
            out[sym] = bar
        return out

    def _warn_loss_columns(self, eps, pe) -> None:
        if eps is None and pe is None:
            logger.warning(
                "exclude_loss 生效但 bars 无 eps/pe_ttm 列 → 本次不做亏损过滤；"
                "YAML filter_rules 需提供 eps，临时开启需写进 filter_rules 由引擎 preload"
            )
        elif eps is None:
            logger.warning("exclude_loss: bars 无 eps 列，回退 pe_ttm<=0"
                           "（tushare 无负 PE）→ 等价于不做亏损过滤")


def _get_board(symbol: str) -> str:
    if symbol.endswith(".BJ"):
        return "BJ"
    code = symbol.split(".", 1)[0]
    return next((p for p in ("688", "300", "301") if code.startswith(p)), "MAIN")
