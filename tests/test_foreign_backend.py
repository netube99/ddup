"""验证 DataBackend ABC 通用性：非 tushare 结构的纯内存假数据库。"""

import pandas as pd

from btcore.backend import DataBackend
from btcore.engine import Engine
from btcore.provider import DataProvider


class ForeignBackend(DataBackend):
    """内存 list[dict] 假后端：价格分、CUSTOM_NNN 代码、连续自然日、含 sentiment_score。"""

    def __init__(self):
        self._dividends = {
            "20240103": {"CUSTOM_001": {"stk_div": 0.0, "cash_div": 0.05}},
            "20240107": {"CUSTOM_005": {"stk_div": 0.3, "cash_div": 0.0}},
        }
        self._raw_rows, prev = [], {}
        for day in range(10):
            ds = f"202401{day + 1:02d}"
            divs = self._dividends.get(ds, {})
            for sid in range(1, 11):
                sym, base = f"CUSTOM_{sid:03d}", 1000 + sid * 50 + day * 10
                pc = prev.get(sym)
                if pc is not None:
                    if div := divs.get(sym):
                        pc = (pc - div["cash_div"]) / (1.0 + div["stk_div"])
                    up, down = round(pc * 1.1, 2), round(pc * 0.9, 2)
                else:
                    up = down = None
                self._raw_rows.append([sym, ds, base, base + 30, base - 5, base + 15,
                                       1000000, 10000000, 1.0, pc, up, down])
                prev[sym] = (base + 15) / 100.0
        self._sentiment = {(f"202401{d + 1:02d}", f"CUSTOM_{s:03d}"): 30.0 + s * 7.0 + d * 0.5
                           for d in range(10) for s in range(1, 11)}

    def query_bars(self, symbols: list[str] | None, start: str, end: str,
                   columns: list[str] | None = None) -> pd.DataFrame:
        df = pd.DataFrame([
            {"symbol": r[0], "trade_date": r[1], "open": r[2] / 100.0, "high": r[3] / 100.0,
             "low": r[4] / 100.0, "close": r[5] / 100.0, "vol": r[6], "amount": r[7] / 100.0,
             "adj_factor": r[8], "pre_close": r[9], "up_limit": r[10], "down_limit": r[11],
             "sentiment_score": self._sentiment.get((r[1], r[0]), 50.0)}
            for r in self._raw_rows if (not symbols or r[0] in symbols) and start <= r[1] <= end
        ])
        if df.empty:
            return df
        df.set_index(["trade_date", "symbol"], inplace=True)
        if columns is not None:
            if unknown := set(columns) - set(df.columns):
                raise ValueError(f"query_bars 未知列名: {sorted(unknown)}")
            df = df.loc[:, sorted(set(columns))]
        return df

    def get_calendar(self, start: str, end: str) -> list[str]:
        return [d for i in range(1, 11) if start <= (d := f"202401{i:02d}") <= end]

    def get_dividends_on_date(self, date_str: str) -> dict:
        return self._dividends.get(date_str, {})

    def get_internal_rating(self, symbol: str) -> str:
        return {f"CUSTOM_{s:03d}": "A" if s <= 3 else "B" if s <= 7 else "C"
                for s in range(1, 11)}.get(symbol, "N/A")


class SentimentStrategy:
    """每日买 sentiment_score 最高的未持仓股票。"""

    REQUIRED_FIELDS = ["sentiment_score"]

    def __init__(self, config=None):
        self.config = config or {"slippage_ticks": 0, "max_positions": 3, "top_k": 30}

    def get_universe(self, provider, start, end):
        return None

    def get_factor_universe(self, provider, start, end):
        return None

    def on_start(self, provider, first_date, end_date=None):
        pass

    def select(self, bars, snapshot, provider):
        cands = {s: b for s, b in bars.items() if s not in snapshot.holdings}
        if not cands:
            return {"buy": [], "sell": []}
        return {"buy": [max(cands, key=lambda s: cands[s].get("sentiment_score", 0))], "sell": []}

    def calc_conditions(self, symbol, entry_price, bar, holding_days):
        return []


def test_foreign_backend_e2e_and_provider():
    p = DataProvider(ForeignBackend())
    res = Engine(SentimentStrategy(), p, initial_capital=1_000_000,
                 db_path=":memory:", max_positions=3).run("20240101", "20240110")
    assert "total_return" in res["statistics"] and res["statistics"]["total_days"] >= 1
    assert res["account_daily"] is not None and res["trade_log"] is not None
    bars_df = p.get_engine_bars(None, "20240105")
    assert {"open", "close", "sentiment_score"} <= set(bars_df.columns)
    assert bars_df.loc[pd.IndexSlice["20240105", "CUSTOM_010"], "sentiment_score"] > 90
    hist = p.get_historical_bars(["CUSTOM_001"], "20240105", lookback_days=30)
    dates = hist.index.get_level_values("trade_date").unique()
    assert "20240105" not in dates and "20240104" in dates and "sentiment_score" in hist.columns
    assert [p.backend.get_internal_rating(s) for s in
            ("CUSTOM_001", "CUSTOM_005", "CUSTOM_010", "NONEXISTENT")] == ["A", "B", "C", "N/A"]
