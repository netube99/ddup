"""填表式 SQL（DuckDB）后端：声明“表名.字段名”（或 ATTACH 三段式）自动拼表对齐。"""

import logging
import os
import time
from collections.abc import Callable
from datetime import date, timedelta

import duckdb
import pandas as pd

from btcore.backend import DataBackend
from btcore.database import assert_duckdb_file

logger = logging.getLogger(__name__)
_EXTRAS = {"get_benchmark_bars": "benchmark", "get_st_map": "st",
           "get_stock_industries": "industry", "get_recent_listings": "listings",
           "get_index_members": "index_members"}
_CONTRACT = ("open", "high", "low", "close", "vol",
             "adj_factor", "pre_close", "up_limit", "down_limit")
_DIV = (("ex_date", "dividend_ex_date"), ("stk_div", "dividend_stk_div"),
        ("cash_div", "dividend_cash_div"))
_REQ_LOC = (*_CONTRACT, "calendar_date", *(b for _, b in _DIV))
_CAP_LOC = ("st_symbol", "industry_name", "listing_date", "index_code",
            "index_member", "benchmark_close", "benchmark_adj_factor")
_TOP_KEYS = frozenset(("symbol", "date", *_REQ_LOC, *_CAP_LOC,
                       "extra_fields", "tables", "benchmark_code"))
_RESERVED = {"open_hfq", "high_hfq", "low_hfq", "close_hfq", "pct_chg",
             "idx_ret", "log_mktcap", "industry", "symbol", "trade_date"}
_SEC_REFS = (
    ("calendar", (False, False), [("date", "calendar_date", "date")]),
    ("dividends", (True, False), [(k, b, "date" if k == "ex_date" else None) for k, b in _DIV]),
    ("st", (False, True), [("symbol", "st_symbol", "text")]),
    ("industry", (True, False), [("name", "industry_name", None)]),
    ("listings", (True, False), [("list_date", "listing_date", "date")]),
    ("index_members", (False, True), [("index", "index_code", "text"),
                                      ("member", "index_member", "text")]),
)


def _with_lock_retry(db_path: str, action: str, op: Callable[[], object]):
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"行情数据库不存在: {db_path}")
    assert_duckdb_file(db_path, "行情库")
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            return op()
        except duckdb.Error as exc:
            last_exc = exc
            if not any(k in str(exc).lower() for k in ("conflicting lock", "could not set lock")):
                raise RuntimeError(f"无法只读{action}行情库 {db_path}: {exc}") from exc
            if attempt < 2:
                logger.warning("只读%s %s 失败（%s），2s 后重试 %d/2", action, db_path, exc,
                               attempt + 1)
                time.sleep(2.0)
    raise RuntimeError(
        f"无法只读{action}行情库 {db_path}: {last_exc}。DuckDB 单写者模型下，"
        "上游持写锁时读取会失败；请等待维护完成（或 CHECKPOINT 释放）后重试") from last_exc


def connect_market_db(db_path: str) -> duckdb.DuckDBPyConnection:
    """只读打开 DuckDB 行情库；仅对跨进程写锁冲突短重试。"""
    return _with_lock_retry(db_path, "打开", lambda: duckdb.connect(db_path, read_only=True))


def attach_readonly(conn: duckdb.DuckDBPyConnection, db_path: str, alias: str) -> None:
    """只读 ATTACH DuckDB 行情库到已有连接；仅对写锁冲突短重试。"""
    escaped = db_path.replace("'", "''")
    _with_lock_retry(db_path, "挂载", lambda: conn.execute(
        f"ATTACH '{escaped}' AS {_q(alias)} (TYPE DUCKDB, READ_ONLY)"))


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _qt(table: str) -> str:
    return ".".join(_q(p) for p in table.split("."))


def _split_catalog(table: str) -> tuple[str | None, str]:
    cat, sep, bare = table.partition(".")
    return (cat, bare) if sep else (None, table)


def _build_query_sql(tables: list[tuple[str, dict]], with_symbols: bool,
                     keys: Callable[[str], tuple[str, str]]) -> str:
    """编译多表键外并集查询 SQL；symbols 过滤内联子查询以利下推。"""
    sym_sql = ' WHERE "symbol" IN (SELECT "symbol" FROM _ddup_symbols)' if with_symbols else ""
    selects, joins = ['"symbol"', '"trade_date"'], []
    for i, (table, cols) in enumerate(tables):
        ksym, kdate = keys(table)
        proj = [f'{_q(ksym)} AS "symbol"', f'{_q(kdate)} AS "trade_date"',
                *(f"{_q(p)} AS {_q(c)}" for c, p in cols.items())]
        selects += [f"t{i}.{_q(c)}" for c in cols]
        sub = f"(SELECT {', '.join(proj)} FROM {_qt(table)}{sym_sql}) AS t{i}"
        joins.append(sub if not joins else f'FULL OUTER JOIN {sub} USING ("symbol", "trade_date")')
    return (f"SELECT {', '.join(selects)} FROM {' '.join(joins)}"
            ' WHERE "trade_date" >= ? AND "trade_date" <= ?')


class GenericSQLBackend(DataBackend):
    """通用 DuckDB 后端：填表声明位置，支持 db_path 或外部注入 conn。"""

    def __init__(self, form: dict, db_path: str | None = None, *,
                 conn: duckdb.DuckDBPyConnection | None = None):
        self._c = _compile_form(form)
        if (db_path is None) == (conn is None):
            raise ValueError("db_path 与 conn 必须二选一")
        self._owns_conn = conn is None
        self.db_path = "" if conn is not None else str(db_path)
        self._conn = conn if conn is not None else connect_market_db(db_path)
        for meth, sec in _EXTRAS.items():
            if sec in self._c["sections"] and getattr(type(self), meth, None) is None:
                setattr(self, meth, getattr(self, f"_impl_{meth}"))
        self._sql_cache, self._symbols_key, self._table_columns = {}, None, {}
        self._check_schema()
        self._div_idx = self._div_bounds = None

    def set_dividend_bounds(self, start: str, end: str) -> None:
        """设置分红索引 ex_date 剪枝窗口；窗口外日期自动回表。"""
        self._div_bounds = (start, end)

    def close(self) -> None:
        """注销内部 symbols 视图；仅自有连接会被关闭。"""
        if self._symbols_key is not None:
            self._conn.unregister("_ddup_symbols")
            self._symbols_key = None
        if self._owns_conn:
            self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def backend_bar_columns(self) -> set[str]:
        """返回表单 panel 可供给的全部 canonical 列名。"""
        return {k for cols in self._c["panel"].values() for k in cols}

    def query_bars(self, symbols: list[str] | None, start: str, end: str,
                   columns: list[str] | None = None) -> pd.DataFrame:
        """按列裁剪与键外并集查询日线面板，重复键 fail-fast。"""
        all_fields = self.backend_bar_columns()
        wanted = all_fields if columns is None else set(columns)
        if unknown := wanted - all_fields:
            raise ValueError(f"query_bars 未知列名: {sorted(unknown)}（未在表单中声明）")
        if (symbols is not None and not symbols) or not (tables := [
                (t, k) for t, cols in self._c["panel"].items()
                if (k := {c: p for c, p in cols.items() if c in wanted})]):
            return pd.DataFrame(
                index=pd.MultiIndex.from_arrays([[], []], names=["trade_date", "symbol"]))
        if symbols is not None and (sym_key := tuple(symbols)) != self._symbols_key:
            if self._symbols_key is not None:
                self._conn.unregister("_ddup_symbols")
            self._conn.register("_ddup_symbols", pd.DataFrame({"symbol": list(symbols)}))
            self._symbols_key = sym_key
        df = self._conn.execute(self._cached_query_sql(tables, symbols is not None),
                                [start, end]).df()
        if (dup := df.duplicated(subset=["trade_date", "symbol"], keep=False)).any():
            sample = df.loc[dup, ["trade_date", "symbol"]].head(3).values.tolist()
            culprit = self._find_duplicate_table(tables, start, end, symbols)
            msg = ("各源表在窗口内无重复行，请检查键列 NULL 行" if culprit == "unknown"
                   else f"表 {culprit} 存在重复的 (交易日, 代码) 键，请检查源表或 tables 键声明")
            raise ValueError(f"查询结果出现重复的 (交易日, 代码) 键，示例 {sample}：{msg}")
        return df.set_index(["trade_date", "symbol"]).sort_index()

    def _cached_query_sql(self, tables: list[tuple[str, dict]], with_symbols: bool) -> str:
        key = (tuple((t, tuple(cols.items())) for t, cols in tables), with_symbols)
        if key not in self._sql_cache:
            self._sql_cache[key] = _build_query_sql(tables, with_symbols, self._keys)
        return self._sql_cache[key]

    def _table_column_names(self, table: str) -> set[str]:
        if (cols := self._table_columns.get(table.lower())) is None:
            cat, bare = _split_catalog(table)
            cond = " AND lower(table_catalog)=lower(?)" if cat is not None else ""
            params = [bare] if cat is None else [bare, cat]
            cols = self._table_columns[table.lower()] = {r[0] for r in self._conn.execute(
                "SELECT column_name FROM information_schema.columns"
                f" WHERE lower(table_name)=lower(?){cond}", params).fetchall()}
        return cols

    def _find_duplicate_table(self, tables: list[tuple[str, dict]], start: str, end: str,
                              symbols: list[str] | None) -> str:
        for table, _ in tables:
            ksym, kdate = self._keys(table)
            sym_sql = f" AND {_q(ksym)} IN ({','.join('?' * len(symbols))})" if symbols else ""
            if self._conn.execute(
                f"SELECT 1 FROM {_qt(table)} WHERE {_q(kdate)} >= ? AND {_q(kdate)} <= ?{sym_sql}"
                f" GROUP BY {_q(ksym)}, {_q(kdate)} HAVING COUNT(*) > 1 LIMIT 1",
                [start, end, *(symbols or ())]).fetchone():
                return table
        return "unknown"

    def get_calendar(self, start: str, end: str) -> list[str]:
        """返回 [start, end] 去重升序交易日列表。"""
        sec = self._c["sections"]["calendar"]
        dcol, (frag, fparams) = _q(sec["date"]), self._filter_sql(sec["table"])
        return [r[0] for r in self._conn.execute(
            f"SELECT DISTINCT {dcol} FROM {_qt(sec['table'])}"
            f" WHERE {f'({frag}) AND ' if frag else ''}{dcol} >= ? AND {dcol} <= ?"
            f" ORDER BY {dcol}", (*fparams, start, end)).fetchall()]

    def _build_dividend_index(self, bounds: tuple[str, str] | None) -> dict:
        sec = self._c["sections"]["dividends"]
        table, (sym, _) = sec["table"], self._keys(sec["table"])
        frag, fparams = self._filter_sql(table)
        parts = [p for p in (frag, f"{_q(sec['ex_date'])} BETWEEN ? AND ?" if bounds else "") if p]
        where = f" WHERE {' AND '.join(parts)}" if parts else ""
        has_ev = {"end_date", "ann_date"} <= self._table_column_names(table)
        cur = self._conn.execute(
            f"SELECT {_q(sym)} AS sym, {_q(sec['stk_div'])} AS stk, {_q(sec['cash_div'])} AS cash,"
            f" {_q(sec['ex_date'])} AS ex{', end_date AS endd, ann_date AS annd' if has_ev else ''}"
            f" FROM {_qt(table)}{where}{' ORDER BY ann_date DESC NULLS LAST' if has_ev else ''}",
            (*fparams, *(bounds or ())))
        names = [d[0] for d in cur.description]
        return self._merge_div_rows([dict(zip(names, r)) for r in cur.fetchall()], has_ev)

    @staticmethod
    def _merge_div_rows(rows: list[dict], has_ev: bool) -> dict:
        idx, endds = {}, {}
        for r in rows:
            ex, sym, endd = r["ex"], r["sym"], r.get("endd")
            stk, cash = r["stk"] or 0.0, r["cash"] or 0.0
            prev, seen = idx.setdefault(ex, {}).get(sym), endds.setdefault((ex, sym), set())
            if prev is None:
                idx[ex][sym] = {"stk_div": stk, "cash_div": cash}
            elif not ((has_ev and endd in seen)
                      or (prev["stk_div"] == stk and prev["cash_div"] == cash)):
                logger.warning("dividend 表 %s %s 同除权日多%s异值，按叠加求和: %s + %s", ex, sym,
                               "事件" if has_ev else "行", prev, {"stk_div": stk, "cash_div": cash})
                prev["stk_div"] += stk
                prev["cash_div"] += cash
            if has_ev:
                seen.add(endd)
        return idx

    def get_dividends_on_date(self, date_str: str) -> dict:
        """返回指定除权日归并后的分红送转记录；窗口外日期回表查询。"""
        if self._div_bounds and not (self._div_bounds[0] <= date_str <= self._div_bounds[1]):
            return self._build_dividend_index((date_str, date_str)).get(date_str, {})
        if self._div_idx is None:
            self._div_idx = self._build_dividend_index(self._div_bounds)
        return self._div_idx.get(date_str, {})

    def _impl_get_benchmark_bars(self, code: str | None = None, start: str = "",
                                 end: str = "") -> pd.DataFrame | None:
        sec = self._c["sections"]["benchmark"]
        if not (code := code or sec.get("code")):
            raise ValueError("未填 benchmark_code（默认基准代码），调用需显式传 code")

        def fetch(table: str, col: str, alias: str) -> pd.DataFrame:
            sym, dt = self._keys(table)
            df = self._conn.execute(
                f"SELECT {_q(dt)} AS trade_date, {_q(col)} AS {alias} FROM {_qt(table)}"
                f" WHERE {_q(sym)}=? AND {_q(dt)}>=? AND {_q(dt)}<=? ORDER BY {_q(dt)}",
                [code, start, end]).df()
            if (dup := df["trade_date"].duplicated(keep=False)).any():
                raise ValueError(f"基准表 {table} 存在重复的 (代码, 交易日) 键，code={code} "
                                 f"示例 {df.loc[dup, 'trade_date'].head(3).tolist()}：请检查源表")
            return df

        if (df := fetch(sec["close_table"], sec["close"], "close")).empty:
            return None
        df["hfq_close"] = df["close"]
        if sec["adj_table"] is not None:
            adj = fetch(sec["adj_table"], sec["adj"], "adj_factor")
            df = df.merge(adj, on="trade_date", how="left")
            if adj.empty:
                logger.warning("%s 无 %s 复权因子，benchmark 退化为未复权 close",
                               sec["adj_table"], code)
            else:
                if (miss_n := int((miss := df["adj_factor"].isna()).sum())) > 0:
                    md = df.loc[miss, "trade_date"]
                    logger.warning("benchmark %s 复权因子缺失 %d/%d 日（%s ~ %s），含 NaN",
                                   code, miss_n, len(df), md.min(), md.max())
                df["hfq_close"] = df["close"] * df["adj_factor"] / adj.iloc[0]["adj_factor"]
        df["trade_date"] = pd.to_datetime(df["trade_date"])
        return df.set_index("trade_date")[["hfq_close"]]

    def _date_map(self, sec_name: str, sym_field: str, cond: str, params: tuple) -> dict:
        sec = self._c["sections"][sec_name]
        _, dcol = self._keys(sec["table"])
        frag, fparams = self._filter_sql(sec["table"])
        where = f"{cond}{' AND ' + frag if frag else ''}"
        rows = self._conn.execute(
            f"SELECT {_q(sec[sym_field])}, {_q(dcol)} FROM {_qt(sec['table'])}"
            f" WHERE {where} ORDER BY {_q(dcol)}", (*params, *fparams)).fetchall()
        out: dict[str, set[str]] = {}
        for sym, dt in rows:
            out.setdefault(dt, set()).add(sym)
        return out

    def _impl_get_st_map(self, from_date: str) -> dict[str, set[str]]:
        _, dcol = self._keys(self._c["sections"]["st"]["table"])
        return self._date_map("st", "symbol", f"{_q(dcol)} >= ?", (from_date,))

    def _impl_get_stock_industries(self, ts_codes: list[str]) -> dict[str, str]:
        if not ts_codes:
            return {}
        sec = self._c["sections"]["industry"]
        sym, _ = self._keys(sec["table"])
        return {r[0]: r[1] for r in self._conn.execute(
            f"SELECT {_q(sym)}, {_q(sec['name'])} FROM {_qt(sec['table'])}"
            f" WHERE {_q(sym)} IN ({','.join('?' * len(ts_codes))})", ts_codes).fetchall()
            if r[1] is not None}

    def _impl_get_recent_listings(self, cutoff_days: int = 60,
                                  as_of: str | None = None) -> set[str]:
        sec = self._c["sections"]["listings"]
        sym, _ = self._keys(sec["table"])
        lcol, as_of = _q(sec["list_date"]), as_of or date.today().strftime("%Y%m%d")
        cutoff = (date.fromisoformat(as_of) - timedelta(days=cutoff_days)).strftime("%Y%m%d")
        return {r[0] for r in self._conn.execute(
            f"SELECT {_q(sym)} FROM {_qt(sec['table'])} WHERE {lcol} BETWEEN ? AND ?",
            (cutoff, as_of)).fetchall()}

    def _impl_get_index_members(self, index_codes: list[str], start: str,
                                end: str) -> dict[str, set[str]]:
        if not index_codes:
            return {}
        sec = self._c["sections"]["index_members"]
        _, dcol = self._keys(sec["table"])
        ph = ",".join("?" * len(index_codes))
        cond = f"{_q(sec['index'])} IN ({ph}) AND {_q(dcol)} BETWEEN ? AND ?"
        return self._date_map("index_members", "member", cond, (*index_codes, start, end))

    def _keys(self, table: str) -> tuple[str, str]:
        return self._c["keys"].get(table, (self._c["ksym"], self._c["kdate"]))

    def _filter_sql(self, table: str) -> tuple[str, list]:
        items = list((self._c["filters"].get(table) or {}).items())
        frag = [f"{_q(c)} IS NOT NULL" if v is None else f"{_q(c)} = ?" for c, v in items]
        if sql := self._c["filters_sql"].get(table):
            frag.append(f"({sql})")
        return " AND ".join(frag), [v for _, v in items if v is not None]

    def _check_schema(self) -> None:
        c, secs, refs, probes = self._c, self._c["sections"], {}, {}

        def add_keys(table: str, wsym: bool, wdt: bool, lbl: str):
            ksym, kdate = self._keys(table)
            for flag, col, tag, kind in ((wsym, ksym, "代码列", "text"),
                                         (wdt, kdate, "日期列", "date")):
                if flag:
                    refs.setdefault(table, {})[col] = f"{lbl}{tag}"
                    probes[(table, col, kind)] = None

        for table, cols in c["panel"].items():
            add_keys(table, True, True, f"表 {table} ")
            refs[table].update({p: f"字段 {canon!r}" for canon, p in cols.items()})
        for name, (wsym, wdt), fields in _SEC_REFS:
            if sec := secs.get(name):
                add_keys(sec["table"], wsym, wdt, f"表 {sec['table']} ")
                for field, blank, kind in fields:
                    refs.setdefault(sec["table"], {})[sec[field]] = f"'{blank}'"
                    if kind:
                        probes[(sec["table"], sec[field], kind)] = None
        if sec := secs.get("benchmark"):
            for tk, ck, blank in (("close_table", "close", "benchmark_close"),
                                  ("adj_table", "adj", "benchmark_adj_factor")):
                if tbl := sec[tk]:
                    add_keys(tbl, True, True, "benchmark ")
                    refs[tbl][sec[ck]] = f"'{blank}'"
        for table, fcols in c["filters"].items():
            refs.setdefault(table, {}).update({col: f"filters[{table!r}]" for col in fcols})

        cur_db = self._conn.execute("SELECT current_database()").fetchone()[0]
        rkeys = {t: ((cat or cur_db).lower(), bare.lower())
                 for t in sorted(refs) for cat, bare in [_split_catalog(t)]}
        bnames = sorted({k[1] for k in rkeys.values()})
        ph = ",".join("?" * len(bnames))
        have_t = {(r[0].lower(), r[1].lower()) for r in self._conn.execute(
            "SELECT table_catalog, table_name FROM information_schema.tables"
            f" WHERE lower(table_name) IN ({ph})", bnames).fetchall()}
        if missing := sorted(t for t, k in rkeys.items() if k not in have_t):
            raise ValueError(f"表单引用的表在库中不存在: {missing}")
        have_raw: dict[tuple[str, str], set[str]] = {}
        for cat, tbl, col in self._conn.execute(
            "SELECT table_catalog, table_name, column_name FROM information_schema.columns"
            f" WHERE lower(table_name) IN ({ph})", bnames).fetchall():
            have_raw.setdefault((cat.lower(), tbl.lower()), set()).add(col)
        self._table_columns |= {t.lower(): have_raw[k] for t, k in rkeys.items() if k in have_raw}
        have_low = {k: {x.lower() for x in v} for k, v in have_raw.items()}
        if bad := [f"{t}.{col}（{desc}）" for t, cols in refs.items() for col, desc in cols.items()
                   if col.lower() not in have_low.get(rkeys[t], set())]:
            raise ValueError(f"表单引用的列在库中不存在: {bad}")
        for table, col, kind in probes:
            row = self._conn.execute(f"SELECT typeof({_q(col)}), {_q(col)} FROM {_qt(table)}"
                                     f" WHERE {_q(col)} IS NOT NULL LIMIT 1").fetchone()
            if row and not (row[0] == "VARCHAR" and (kind != "date" or (
                    isinstance(row[1], str) and len(row[1]) == 8 and row[1].isdigit()))):
                exp = "YYYYMMDD 文本（VARCHAR，8 位数字）" if kind == "date" else "VARCHAR"
                raise ValueError(f"表 {table} 的列 {col} 应为{exp}，实测类型 {row[0]} 值 "
                                 f"{row[1]!r}：键列类型不匹配会使对齐失真或查询报错")


def _parse_loc(form: dict, name: str) -> tuple[str, str] | None:
    """解析位置空为 (表名, 字段名)，支持三段式 '库名.表名.字段名'。"""
    if (val := form.get(name)) is None:
        return None
    table, sep, col = val.rpartition(".") if isinstance(val, str) else ("", "", "")
    if not sep or not table or not col:
        raise ValueError(f"表单 {name!r} 需填 '表名.字段名'，实际值: {val!r}")
    return table, col


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


def _compile_form(form: dict) -> dict:
    _require(isinstance(form, dict), "表单必须是 dict（填表模板见 docs/backend_guide.md）")
    _require(not (unknown := set(form) - _TOP_KEYS), f"表单存在未知键 {sorted(unknown)}")
    if missing := [n for n in ("symbol", "date", *_REQ_LOC) if form.get(n) is None]:
        raise ValueError(f"表单缺少必需项 {missing[0]!r}")
    for name in ("symbol", "date"):
        _require(isinstance(v := form[name], str) and bool(v.strip()) and "." not in v,
                 f"表单 {name!r} 只需填列名（不带表名），实际值: {v!r}")
    locs = {n: loc for n in _REQ_LOC + _CAP_LOC if (loc := _parse_loc(form, n))}
    declared, panel = {t for t, _ in locs.values()}, {}
    _require(isinstance(extra := form.get("extra_fields") or {}, dict),
             "'extra_fields' 必须是 {字段名: '表名.字段名'} 的 dict")
    for c in _CONTRACT:
        panel.setdefault(locs[c][0], {})[c] = locs[c][1]
    for c in extra:
        _require(c not in _RESERVED and c not in _TOP_KEYS,
                 f"extra_fields[{c!r}] 是引擎派生/保留名，不应填写")
        tbl, col = _parse_loc(extra, c)
        panel.setdefault(tbl, {})[c] = col
        declared.add(tbl)
    _require(len({locs[b][0] for _, b in _DIV}) == 1,
             "dividend_ex_date / dividend_stk_div / dividend_cash_div 必须在同一张表")
    sections: dict[str, dict] = {
        "calendar": {"table": locs["calendar_date"][0], "date": locs["calendar_date"][1]},
        "dividends": {"table": locs["dividend_ex_date"][0], **{k: locs[b][1] for k, b in _DIV}},
        **{n: {"table": locs[b][0], f: locs[b][1]} for n, b, f in (
            ("st", "st_symbol", "symbol"), ("industry", "industry_name", "name"),
            ("listings", "listing_date", "list_date")) if b in locs}}
    _require(("index_code" in locs) == ("index_member" in locs),
             "'index_code' 与 'index_member' 必须成对填写")
    if "index_code" in locs:
        _require(locs["index_code"][0] == locs["index_member"][0],
                 "'index_code' 与 'index_member' 必须在同一张表")
        sections["index_members"] = {"table": locs["index_code"][0], "index": locs["index_code"][1],
                                     "member": locs["index_member"][1]}
    _require(not ("benchmark_adj_factor" in locs and "benchmark_close" not in locs),
             "'benchmark_adj_factor' 不能脱离 'benchmark_close' 单独填写")
    if "benchmark_close" in locs:
        code, adj = form.get("benchmark_code"), locs.get("benchmark_adj_factor")
        _require(code is None or isinstance(code, str), "'benchmark_code' 必须是基准代码字符串")
        sections["benchmark"] = {
            "close_table": locs["benchmark_close"][0], "close": locs["benchmark_close"][1],
            "adj_table": adj[0] if adj else None, "adj": adj[1] if adj else None, "code": code}
    role_tables = {sections[n]["table"] for n in ("calendar", "dividends", "st", "index_members")
                   if n in sections}
    _require(isinstance(tables_opt := form.get("tables") or {}, dict),
             "'tables' 必须是 {表名: {...}} 的 dict")
    _require(not (stray := set(tables_opt) - declared),
             f"tables 中的表未被任何字段引用: {sorted(stray)}")
    ksym, kdate, keys, filters, filters_sql = form["symbol"], form["date"], {}, {}, {}
    for tbl, opt in tables_opt.items():
        _require(isinstance(opt, dict), f"tables[{tbl!r}] 必须是 dict")
        _require(not (bad := set(opt) - {"filter", "filter_sql", "symbol", "date"}),
                 f"tables[{tbl!r}] 存在未知键 {sorted(bad)}")
        _require(not (("filter" in opt or "filter_sql" in opt) and tbl not in role_tables),
                 f"tables[{tbl!r}] 的 filter 只对日历/分红/ST/指数成分表有效")
        if "symbol" in opt or "date" in opt:
            keys[tbl] = (opt.get("symbol", ksym), opt.get("date", kdate))
        for k, typ, desc, dst in (("filter", dict, "{列: 值} dict", filters),
                                  ("filter_sql", str, "SQL 字符串", filters_sql)):
            if k in opt:
                _require(isinstance(opt[k], typ), f"tables[{tbl!r}] 的 {k!r} 必须是 {desc}")
                dst[tbl] = opt[k]
    return {"ksym": ksym, "kdate": kdate, "panel": panel, "keys": keys,
            "filters": filters, "filters_sql": filters_sql, "sections": sections}
