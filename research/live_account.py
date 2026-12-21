"""实盘 V2 账户层 — 独立版本化 DuckDB 账本（docs/live_redesign.md §3）。"""

import hashlib
import json
import logging
import math
import os
from contextlib import contextmanager
from dataclasses import dataclass, field, make_dataclass
from datetime import datetime, timezone

import duckdb

from btcore.database import assert_duckdb_file
from btcore.database import transaction as db_transaction

logger = logging.getLogger(__name__)
SCHEMA_VERSION, DEFAULT_CASH_TOLERANCE = 2, 0.01
SIDE_BUY, SIDE_SELL = "BUY", "SELL"
SIDES = frozenset({SIDE_BUY, SIDE_SELL})
SNAPSHOT_CANDIDATE, SNAPSHOT_CONFIRMED, SNAPSHOT_EXPIRED = "candidate", "confirmed", "expired"
CASH_DEPOSIT, CASH_WITHDRAWAL, CASH_FEE = "deposit", "withdrawal", "fee"
CASH_DIVIDEND, CASH_TAX, CASH_EXPLICIT_ADJUSTMENT = "dividend", "tax", "explicit_adjustment"
_CATEGORY_SIGN = {CASH_DEPOSIT: 1, CASH_WITHDRAWAL: -1, CASH_FEE: -1,
                  CASH_DIVIDEND: 1, CASH_TAX: -1, CASH_EXPLICIT_ADJUSTMENT: 0}
CASH_FLOW_CATEGORIES = frozenset(_CATEGORY_SIGN)
POLICY_MANAGED, POLICY_EXIT_ONLY, POLICY_OBSERVE = "managed", "exit_only", "observe"
HOLDING_POLICIES = frozenset({POLICY_MANAGED, POLICY_EXIT_ONLY, POLICY_OBSERVE})
SHARE_ADJ_CORPORATE_ACTION, SHARE_ADJ_MANUAL = "corporate_action", "manual"
SHARE_ADJ_CATEGORIES = frozenset({SHARE_ADJ_CORPORATE_ACTION, SHARE_ADJ_MANUAL})
_FEE_KEYS = ("fee_commission", "fee_tax", "fee_transfer", "fee_other")
CORRECTION_FIELDS = frozenset({"date", "price", "quantity", *_FEE_KEYS})
CORRECTION, VOID = "correction", "void"
_FACT_TABLES = ("acct_fills", "acct_cash_flows", "acct_share_adjustments")

class LiveAccountError(Exception):
    code = "account_error"
class AccountValidationError(LiveAccountError):
    code = "validation"
class AccountConflictError(LiveAccountError):
    code = "conflict"
class LedgerSchemaError(LiveAccountError):
    code = "schema"
class LedgerPathError(LiveAccountError):
    code = "not_found"
class AccountStateError(LiveAccountError):
    code = "state"

def _num(value, name: str) -> float:
    if isinstance(value, bool):
        raise AccountValidationError(f"{name} 非数值（布尔）: {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise AccountValidationError(f"{name} 非法（非数值）: {value!r}") from None
    if not math.isfinite(number):
        raise AccountValidationError(f"{name} 非法（NaN/Inf）: {value!r}")
    return number

require_finite = _num

def validate_date_format(value, name: str = "date") -> str:
    if len(text := str(value)) != 8 or not text.isdigit():
        raise AccountValidationError(f"{name} 需为 YYYYMMDD: {value!r}")
    try:
        datetime.strptime(text, "%Y%m%d")
    except ValueError:
        raise AccountValidationError(f"{name} 非法日期: {value!r}") from None
    return text
def require_whole_int(value, name: str, minimum: int | None = None) -> int:
    if isinstance(value, bool):
        raise AccountValidationError(f"{name} 非法整数（布尔）: {value!r}")
    if isinstance(value, int):
        number = value
    else:
        if not (nf := _num(value, name)).is_integer():
            raise AccountValidationError(f"{name} 必须为整数: {value!r}")
        number = int(nf)
    if minimum is not None and number < minimum:
        raise AccountValidationError(f"{name} 不能小于 {minimum}: {value!r}")
    return number
def _check_bound(value, name: str, *, allow_zero: bool) -> float:
    n = _num(value, name)
    if (n < 0) if allow_zero else (n <= 0):
        raise AccountValidationError(
            f"{name} {'不能为负' if allow_zero else '必须为正数'}: {value!r}")
    return n
def require_positive_price(value, name: str) -> float:
    return _check_bound(value, name, allow_zero=False)
def require_non_negative(value, name: str) -> float:
    return _check_bound(value, name, allow_zero=True)
def require_text(value, name: str) -> str:
    if not isinstance(value, str) or not (text := value.strip()):
        raise AccountValidationError(f"{name} 必须为非空字符串: {value!r}")
    return text
def optional_text(value, name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise AccountValidationError(f"{name} 必须为字符串: {value!r}")
    return value.strip()

def _r6(v: float) -> float: return round(float(v), 6)
def _now() -> str: return datetime.now().isoformat(timespec="microseconds")
def _now_utc() -> str: return datetime.now(timezone.utc).isoformat(timespec="seconds")
def _sha1(text: str) -> str: return hashlib.sha1(text.encode("utf-8")).hexdigest()
def _json(payload, *, compact: bool = False) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":") if compact else None, default=str)
def _content_hash(payload) -> str:
    return hashlib.sha256(_json(payload, compact=True).encode("utf-8")).hexdigest()

def _same_content(stored: dict, incoming: dict) -> bool:
    return all(k in incoming and (
        _r6(v) == _r6(incoming[k]) if isinstance(v, float) or isinstance(incoming[k], float)
        else v == incoming[k]) for k, v in stored.items())
def _conflict(kind: str, identity: tuple, stored: dict, incoming: dict) -> AccountConflictError:
    return AccountConflictError(f"{kind}身份 {identity} 已存在且内容不同: {stored} vs {incoming}")
def _dc(name: str, /, *, _frozen: bool = True, _module: str = __name__, _ns=None, **fields):
    return make_dataclass(name, [(k, *(v if isinstance(v, tuple) else (v,)))
                                 for k, v in fields.items()],
                          frozen=_frozen, module=_module, namespace=_ns or {})

SnapshotHolding = _dc("SnapshotHolding", symbol=str, shares=int, available=int,
                      cost=(float | None, None))
AccountSnapshot = _dc("AccountSnapshot", snapshot_id=int, status=str, as_of=str, captured_at=str,
                      source=str, import_id=str, cash_balance=float, cash_available=float,
                      holdings=(dict, field(default_factory=dict)), note=(str, ""),
                      raw_json=(str, ""), content_hash=(str, ""))
CashDiff = _dc("CashDiff", expected=float, actual=float, delta=float)
HoldingDiff = _dc("HoldingDiff", symbol=str, expected=int, actual=int, delta=int)

@dataclass(frozen=True)
class SnapshotDiff:
    cash: CashDiff | None
    holding_diffs: dict = field(default_factory=dict)
    tolerance: float = DEFAULT_CASH_TOLERANCE

    @property
    def clean(self) -> bool: return self.cash is None and not self.holding_diffs

    def summary(self) -> str:
        c = self.cash
        parts = ([f"cash expected={c.expected:.2f} actual={c.actual:.2f} delta={c.delta:+.2f}"]
                 if c is not None else []) + [
            f"{s} expected={d.expected} actual={d.actual}"
            for s, d in sorted(self.holding_diffs.items())]
        return "; ".join(parts) or "clean"

_RF = dict(snapshot=AccountSnapshot, diff=SnapshotDiff | None, confirmed=bool, action=str)
ImportSnapshotResult = _dc("ImportSnapshotResult", **_RF)
SnapshotReviewResult = _dc("SnapshotReviewResult", **_RF)
FillRecord = _dc("FillRecord", fill_id=int, source=str, trade_id=str, date=str, symbol=str,
                 side=str, quantity=int, price=float, **{k: (float, 0.0) for k in _FEE_KEYS},
                 plan_id=(str, ""), order_ref=(str, ""), external=(bool, False),
                 note=(str, ""), created_at=(str, ""), superseded_by=(int | None, None))
ImportFillsResult = _dc("ImportFillsResult", appended=int, skipped=int,
                        fills=(tuple, ()), action=(str, "imported"))
FillCorrection = _dc("FillCorrection", correction_id=int, fill_id=int, target_trade_id=str,
                     kind=str, date=str, fields=dict, source=str, event_id=str,
                     note=(str, ""), created_at=(str, ""))
CashFlow = _dc("CashFlow", flow_id=int, date=str, category=str, amount=float, symbol=(str, ""),
               source=(str, ""), event_id=(str, ""), note=(str, ""),
               created_at=(str, ""), superseded_by=(int | None, None))
ShareAdjustment = _dc("ShareAdjustment", adj_id=int, date=str, symbol=str, delta_shares=int,
                      category=str, reason=(str, ""), source=(str, ""), event_id=(str, ""),
                      created_at=(str, ""), superseded_by=(int | None, None))
TakeoverRecord = _dc("TakeoverRecord", takeover_id=int, snapshot_id=int, as_of=str,
                     reason=str, diff_json=str, created_at=(str, ""))
AuditEvent = _dc("AuditEvent", event_seq=int, at=str, actor=str, action=str,
                 subject_type=str, subject_id=str, detail_json=str)
ProjectedHolding = _dc(
    "ProjectedHolding", symbol=str, shares=int, cost_amount=(float, 0.0), cost_known=(bool, False),
    _frozen=False, _ns={"avg_cost": property(
        lambda s: s.cost_amount / s.shares if s.cost_known and s.shares > 0 else None)})
ProjectedState = _dc("ProjectedState", base_snapshot_id=int, base_as_of=str, cash=float,
                     cash_available=float, holdings=(dict, field(default_factory=dict)),
                     projected_through=(str, ""), pre_base_fact_count=(int, 0))
EquityView = _dc("EquityView", cash=float, holdings_value=float | None,
                 total=float | None, missing_prices=(tuple, ()))
PnLView = _dc("PnLView", opening_as_of=str | None, closing_as_of=str | None,
              opening_equity=float | None, closing_equity=float | None,
              net_external_flows=float, investment_pnl=float | None,
              complete=bool, reasons=(tuple, ()))
PendingCandidate = _dc("PendingCandidate", snapshot_id=int, as_of=str, source=str,
                       import_id=str, diff=SnapshotDiff)
HoldingPolicy = _dc("HoldingPolicy", symbol=str, policy=str, reason=str, expire_date=str | None,
                    anchor_date=str | None, anchor_price=float | None, updated_at=str)
LedgerStatus = _dc("LedgerStatus", schema_version=int, account_id=str, broker=str, created_at=str,
                   confirmed_snapshot=AccountSnapshot | None, pending=tuple,
                   history_incomplete=bool, gap_count=int, counts=dict,
                   projected=ProjectedState | None)

def _ddl(tables: tuple[tuple[str, str], ...]) -> str:
    return "\n".join(f"CREATE TABLE IF NOT EXISTS {t} ({c});" for t, c in tables)

_NN, _DV0, _DVS = "NOT NULL", "DOUBLE NOT NULL DEFAULT 0", "VARCHAR NOT NULL DEFAULT ''"
_ACCOUNT_SCHEMA_SQL = _ddl((
    ("acct_meta", f"key VARCHAR PRIMARY KEY, value VARCHAR {_NN}"),
    ("acct_snapshots", f"snapshot_id INTEGER PRIMARY KEY, status VARCHAR {_NN},"
     f" as_of VARCHAR {_NN}, captured_at VARCHAR {_NN}, source VARCHAR {_NN},"
     f" import_id VARCHAR {_NN}, cash_balance DOUBLE {_NN}, cash_available DOUBLE {_NN},"
     f" note {_DVS}, raw_json {_DVS}, content_hash VARCHAR {_NN}, UNIQUE(source, import_id)"),
    ("acct_snapshot_holdings", f"snapshot_id INTEGER {_NN}, symbol VARCHAR {_NN},"
     f" shares BIGINT {_NN}, available BIGINT {_NN}, cost DOUBLE,"
     " PRIMARY KEY(snapshot_id, symbol)"),
    ("acct_pending_diffs", f"snapshot_id INTEGER {_NN}, kind VARCHAR {_NN}, symbol {_DVS},"
     f" expected DOUBLE {_NN}, actual DOUBLE {_NN}, PRIMARY KEY(snapshot_id, kind, symbol)"),
    ("acct_import_batches", f"source VARCHAR {_NN}, batch_id VARCHAR {_NN},"
     f" content_hash VARCHAR {_NN}, n_rows INTEGER {_NN}, created_at VARCHAR {_NN},"
     " PRIMARY KEY(source, batch_id)"),
    ("acct_fills", f"fill_id INTEGER PRIMARY KEY, source VARCHAR {_NN}, trade_id VARCHAR {_NN},"
     f" date VARCHAR {_NN}, symbol VARCHAR {_NN}, side VARCHAR {_NN}, quantity BIGINT {_NN},"
     f" price DOUBLE {_NN}, fee_commission {_DV0}, fee_tax {_DV0}, fee_transfer {_DV0},"
     f" fee_other {_DV0}, plan_id {_DVS}, order_ref {_DVS}, external BOOLEAN {_NN} DEFAULT FALSE,"
     f" note {_DVS}, created_at VARCHAR {_NN}, superseded_by INTEGER, UNIQUE(source, trade_id)"),
    ("acct_fill_corrections", f"correction_id INTEGER PRIMARY KEY, fill_id INTEGER {_NN},"
     f" kind VARCHAR {_NN}, date VARCHAR {_NN}, fields_json VARCHAR {_NN} DEFAULT '{{}}',"
     f" source VARCHAR {_NN}, event_id VARCHAR {_NN}, note {_DVS}, created_at VARCHAR {_NN},"
     " UNIQUE(source, event_id)"),
    ("acct_cash_flows", f"flow_id INTEGER PRIMARY KEY, date VARCHAR {_NN}, category VARCHAR {_NN},"
     f" amount DOUBLE {_NN}, symbol {_DVS}, source VARCHAR {_NN}, event_id VARCHAR {_NN},"
     f" note {_DVS}, created_at VARCHAR {_NN}, superseded_by INTEGER, UNIQUE(source, event_id)"),
    ("acct_share_adjustments", f"adj_id INTEGER PRIMARY KEY, date VARCHAR {_NN},"
     f" symbol VARCHAR {_NN}, delta_shares BIGINT {_NN}, category VARCHAR {_NN}, reason {_DVS},"
     f" source VARCHAR {_NN}, event_id VARCHAR {_NN}, created_at VARCHAR {_NN},"
     " superseded_by INTEGER, UNIQUE(source, event_id)"),
    ("acct_takeovers", f"takeover_id INTEGER PRIMARY KEY, snapshot_id INTEGER {_NN},"
     f" as_of VARCHAR {_NN}, reason VARCHAR {_NN}, diff_json VARCHAR {_NN},"
     f" created_at VARCHAR {_NN}"),
    ("acct_holding_policies", f"symbol VARCHAR PRIMARY KEY, policy VARCHAR {_NN}, reason {_DVS},"
     f" expire_date VARCHAR, anchor_date VARCHAR, anchor_price DOUBLE, updated_at VARCHAR {_NN}"),
    ("acct_audit", f"event_seq INTEGER PRIMARY KEY, event_at VARCHAR {_NN},"
     f" actor VARCHAR {_NN} DEFAULT 'user', action VARCHAR {_NN}, subject_type {_DVS},"
     f" subject_id {_DVS}, detail_json VARCHAR {_NN} DEFAULT '{{}}'"),
))
_FILL_KEYS = ("fill_id", "source", "trade_id", "date", "symbol", "side", "quantity", "price",
              *_FEE_KEYS, "plan_id", "order_ref", "external", "note", "created_at", "superseded_by")
_FILL_COLS = ", ".join(_FILL_KEYS)
_FILL_STORE_COLS = ("date", "symbol", "side", "quantity", "price", *_FEE_KEYS,
                    "plan_id", "order_ref", "note")
_CORR_SQL = ("SELECT c.correction_id, c.fill_id, f.trade_id, c.kind, c.date, c.fields_json,"
             " c.source, c.event_id, c.note, c.created_at FROM acct_fill_corrections c"
             " JOIN acct_fills f ON f.fill_id = c.fill_id")
_CF_COLS = ("flow_id, date, category, amount, symbol, source, event_id,"
            " note, created_at, superseded_by")
_SA_COLS = ("adj_id, date, symbol, delta_shares, category, reason, source,"
            " event_id, created_at, superseded_by")
_SNAP_COLS = ("snapshot_id, status, as_of, captured_at, source, import_id,"
              " cash_balance, cash_available, note, raw_json, content_hash")

class _SqlMixin:
    """共享 DuckDB 查询、写入与 dataclass 行映射辅助。"""

    def _sql_conn(self): return self._conn if hasattr(self, "_conn") else self.ledger.connection
    def _q1(self, sql: str, *p): return self._sql_conn().execute(sql, p).fetchone()
    def _qa(self, sql: str, *p): return self._sql_conn().execute(sql, p).fetchall()
    def _exec(self, sql: str, *p): return self._sql_conn().execute(sql, p)
    def _tables(self) -> set[str]:
        return {r[0] for r in self._qa("SELECT table_name FROM information_schema.tables")}
    def _scalar(self, sql: str, *p, cast=int): return cast(self._q1(sql, *p)[0])
    def _insert(self, table: str, **row) -> None:
        self._exec(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                   *row.values())
    def _next_id(self, table: str, col: str) -> int:
        return self._scalar(f"SELECT COALESCE(MAX({col}), 0) + 1 FROM {table}")
    def _select(self, table: str, cols: str = "*", order_by: str = "", **where):
        items = [(k, v) for k, v in where.items() if v is not None]
        w = (" WHERE " + " AND ".join(f"{k} = ?" for k, _ in items)) if items else ""
        ob = f" ORDER BY {order_by}" if order_by else ""
        return self._qa(f"SELECT {cols} FROM {table}{w}{ob}", *(v for _, v in items))
    def _select_one(self, table: str, cols: str = "*", **where):
        return self._q1(f"SELECT {cols} FROM {table} WHERE "
                        + " AND ".join(f"{k} = ?" for k in where), *where.values())
    @staticmethod
    def _row_dc(cls, row, *, json_cols=(), tuple_cols=()):
        if row is None:
            return None
        vals = list(row)
        for i in json_cols:
            vals[i] = json.loads(vals[i])
        for i in tuple_cols:
            vals[i] = tuple(json.loads(vals[i]))
        return cls(*vals)
    @classmethod
    def _rows_dc(cls, dc_cls, rows, *, json_cols=(), tuple_cols=()):
        return [cls._row_dc(dc_cls, r, json_cols=json_cols, tuple_cols=tuple_cols) for r in rows]
    def _one_dc(self, cls, table: str, cols: str = "*", *, json_cols=(), tuple_cols=(), **where):
        return self._row_dc(cls, self._select_one(table, cols, **where),
                            json_cols=json_cols, tuple_cols=tuple_cols)
    def _all_dc(self, cls, table: str, cols: str = "*", order_by: str = "", *,
                json_cols=(), tuple_cols=(), **where):
        return self._rows_dc(cls, self._select(table, cols, order_by, **where),
                             json_cols=json_cols, tuple_cols=tuple_cols)
    def _row_dicts(self, sql: str, keys: tuple[str, ...], *p, json_cols=()) -> list[dict]:
        return [{k: (json.loads(v) if k in json_cols else v) for k, v in zip(keys, r)}
                for r in self._qa(sql, *p)]
    def _check_meta_version(self, table: str, ver: int, err_cls, label: str) -> None:
        if (row := self._select_one(table, "value", key="schema_version")) is None:
            self._insert(table, key="schema_version", value=str(ver))
        elif row[0] != str(ver):
            raise err_cls(f"{label} schema_version={row[0]} 不受支持")

class AccountLedger(_SqlMixin):
    """实盘 V2 账本库：单进程串行写，可组合 rollback-only 事务。"""

    def __init__(self, conn: duckdb.DuckDBPyConnection, path: str, *, read_only: bool):
        self._conn, self.path, self.read_only = conn, path, read_only
        self._txn_depth, self._txn_poisoned = 0, False

    @property
    def connection(self) -> duckdb.DuckDBPyConnection: return self._conn
    @property
    def account_id(self) -> str: return self._meta("account_id") or ""
    @property
    def broker(self) -> str: return self._meta("broker") or ""

    @contextmanager
    def transaction(self):
        """可组合事务：最外层唯一 commit/rollback，嵌套失败标 rollback-only。"""
        self._ensure_writable()
        with self._txn():
            yield self._conn
    @contextmanager
    def _txn(self):
        if self._txn_depth > 0:
            self._txn_depth += 1
            try:
                yield self._conn
            except BaseException:
                self._txn_poisoned = True
                raise
            finally:
                self._txn_depth -= 1
            return
        self._txn_depth, self._txn_poisoned = 1, False
        self._conn.begin()
        try:
            yield self._conn
        except BaseException:
            self._conn.rollback()
            raise
        else:
            if self._txn_poisoned:
                self._conn.rollback()
                raise AccountStateError("组合事务内有嵌套操作失败（rollback-only）：外层已整体回滚")
            self._conn.commit()
        finally:
            self._txn_depth, self._txn_poisoned = 0, False
    @contextmanager
    def _audited_txn(self, action: str):
        try:
            with self._txn():
                yield
        except LiveAccountError as exc:
            self._audit_rejection(action, exc)
            raise
    def close(self): self._conn.close()
    def __enter__(self): return self
    def __exit__(self, *exc):
        self.close()
        return False

    @classmethod
    def create(cls, path: str, *, account_id: str, broker: str = "", note: str = "",
               exist_ok: bool = False) -> "AccountLedger":
        account_id = require_text(account_id, "account_id")
        broker, note = optional_text(broker, "broker"), optional_text(note, "note")
        if os.path.exists(path):
            if not exist_ok:
                raise AccountConflictError(f"账本文件已存在: {path}")
            return cls.open(path)
        assert_duckdb_file(path, kind="实盘账本")
        conn = duckdb.connect(path)
        try:
            with db_transaction(conn):
                conn.execute(_ACCOUNT_SCHEMA_SQL)
                conn.executemany("INSERT INTO acct_meta (key, value) VALUES (?, ?)", [
                    ("schema_version", str(SCHEMA_VERSION)), ("account_id", account_id),
                    ("broker", broker), ("note", note), ("created_at", _now())])
                _insert_audit(conn, "create_ledger", "ledger", account_id,
                              {"path": str(path), "schema_version": SCHEMA_VERSION})
        except BaseException:
            conn.close()
            raise
        return cls(conn, path, read_only=False)

    @classmethod
    def open(cls, path: str, *, read_only: bool = False) -> "AccountLedger":
        if not os.path.exists(path):
            raise LedgerPathError(f"账本文件不存在: {path}")
        try:
            assert_duckdb_file(path, kind="实盘账本")
        except ValueError as exc:
            raise LedgerSchemaError(str(exc)) from None
        conn = duckdb.connect(path, read_only=read_only)
        ledger = cls(conn, path, read_only=read_only)
        try:
            ledger._verify_schema()
            if not read_only:
                with db_transaction(conn):
                    conn.execute(_ACCOUNT_SCHEMA_SQL)
        except BaseException:
            conn.close()
            raise
        return ledger

    def _verify_schema(self):
        tables = self._tables()
        if "acct_meta" not in tables:
            if "ledger_meta" in tables:
                try:
                    ver = (r := self._q1("SELECT value FROM ledger_meta WHERE key='schema_version'"
                                         )) and r[0]
                except duckdb.Error:
                    ver = None
                raise LedgerSchemaError(f"{self.path} 是旧 V1 实盘账本（{ver or '未知'}）")
            raise LedgerSchemaError(f"{self.path} 不是实盘 V2 账本库（缺少 acct_meta）")
        if (ver := self._meta("schema_version")) != str(SCHEMA_VERSION):
            raise LedgerSchemaError(f"账本 schema_version={ver} 不受支持（当前 {SCHEMA_VERSION}）")

    def _ensure_writable(self):
        if self.read_only:
            raise AccountStateError("只读连接不能写入账本")
    def _meta(self, key: str) -> str | None:
        return r[0] if (r := self._select_one("acct_meta", "value", key=key)) else None
    def _set_snap_status(self, sid: int, status: str) -> None:
        self._exec("UPDATE acct_snapshots SET status = ? WHERE snapshot_id = ?", status, sid)
        self._exec("DELETE FROM acct_pending_diffs WHERE snapshot_id = ?", sid)

    def _check_candidate(self, sid: int) -> tuple[AccountSnapshot, AccountSnapshot]:
        if (snap := self._load_snapshot(sid)) is None:
            raise AccountStateError(f"快照不存在: snapshot_id={sid}")
        if snap.status != SNAPSHOT_CANDIDATE:
            raise AccountStateError(f"快照 {sid} 状态为 {snap.status}，非候选")
        if (base := self._base_snapshot()) is None or snap.as_of <= base.as_of:
            raise AccountStateError(f"候选快照 {sid} 已被更新基准超越")
        return snap, base
    def _confirm_snap(self, sid: int, as_of: str, action: str, **detail):
        self._set_snap_status(sid, SNAPSHOT_CONFIRMED)
        self._audit(action, "snapshot", sid, as_of=as_of, **detail)
        for (old,) in self._qa("SELECT snapshot_id FROM acct_snapshots WHERE status = ?"
                               " AND as_of <= ?", SNAPSHOT_CANDIDATE, as_of):
            self._set_snap_status(old, SNAPSHOT_EXPIRED)
            self._audit("snapshot_expired", "snapshot", old, as_of_confirmed=as_of)

    def import_snapshot(self, *, as_of, source, import_id, cash=None, cash_balance=None,
                        cash_available=None, holdings=None, note: str = "", raw=None,
                        tolerance: float = DEFAULT_CASH_TOLERANCE) -> ImportSnapshotResult:
        self._ensure_writable()
        with self._txn():
            source, import_id = require_text(source, "source"), require_text(import_id, "import_id")
            as_of, note = validate_date_format(as_of, "as_of"), optional_text(note, "note")
            tolerance = require_non_negative(tolerance, "tolerance")
            bal, avail = _parse_cash_input(cash, cash_balance, cash_available)
            hs = sorted((hmap := _normalize_holdings(holdings, "import_snapshot")).values(),
                        key=lambda x: x.symbol)
            payload = {"as_of": as_of, "cash_balance": _r6(bal), "cash_available": _r6(avail),
                       "holdings": [{"symbol": h.symbol, "shares": h.shares,
                                     "available": h.available,
                                     "cost": None if h.cost is None else _r6(h.cost)} for h in hs]}
            chash = _content_hash(payload)
            raw_json = raw if isinstance(raw, str) else _json(payload)
        with self._audited_txn("import_snapshot"):
            if (ex := self._select_one("acct_snapshots", "snapshot_id, content_hash",
                                       source=source, import_id=import_id)):
                if ex[1] != chash:
                    raise AccountConflictError(f"快照身份 ({source}, {import_id}) 内容不同")
                s = self._load_snapshot(ex[0])
                return ImportSnapshotResult(s, None, s.status == SNAPSHOT_CONFIRMED,
                                            "idempotent_noop")
            if (base := self._base_snapshot()) is not None and as_of < base.as_of:
                raise AccountValidationError(f"快照 as_of={as_of} 早于当前基准 {base.as_of}")
            diff = None if base is None else self._diff_against(base, as_of, bal, hmap, tolerance)
            confirmed = base is None or diff.clean
            sid = self._next_id("acct_snapshots", "snapshot_id")
            self._insert("acct_snapshots", snapshot_id=sid, status=SNAPSHOT_CONFIRMED if confirmed
                         else SNAPSHOT_CANDIDATE, as_of=as_of, captured_at=_now(), source=source,
                         import_id=import_id, cash_balance=bal, cash_available=avail,
                         note=note, raw_json=raw_json, content_hash=chash)
            if hs:
                self._conn.executemany("INSERT INTO acct_snapshot_holdings VALUES (?, ?, ?, ?, ?)",
                                       [(sid, h.symbol, h.shares, h.available, h.cost) for h in hs])
            if confirmed:
                self._audit("snapshot_imported", "snapshot", sid, as_of=as_of,
                            **({"opening": True} if base is None else {}))
                self._confirm_snap(sid, as_of, "snapshot_auto_confirmed",
                                   reason="opening" if base is None else "projection_match")
                action = "opening_confirmed" if base is None else "imported_confirmed"
            else:
                self._store_diff_rows(sid, diff)
                self._audit("snapshot_imported", "snapshot", sid, as_of=as_of,
                            candidate=True, diff=diff.summary())
                action = "stored_candidate"
            return ImportSnapshotResult(self._load_snapshot(sid), diff, confirmed, action)

    def reconcile_candidate(self, snapshot_id: int, *,
                            tolerance: float = DEFAULT_CASH_TOLERANCE) -> SnapshotReviewResult:
        self._ensure_writable()
        with self._txn():
            snapshot_id = require_whole_int(snapshot_id, "snapshot_id", minimum=1)
            tolerance = require_non_negative(tolerance, "tolerance")
        with self._audited_txn("reconcile_candidate"):
            snap, base = self._check_candidate(snapshot_id)
            diff = self._diff_against(base, snap.as_of, snap.cash_balance, snap.holdings, tolerance)
            if diff.clean:
                self._confirm_snap(snapshot_id, snap.as_of, "snapshot_confirmed",
                                   resolution="facts_recorded")
                act = "reconciled_confirmed"
            else:
                self._exec("DELETE FROM acct_pending_diffs WHERE snapshot_id = ?", snapshot_id)
                self._store_diff_rows(snapshot_id, diff)
                self._audit("candidate_refreshed", "snapshot", snapshot_id,
                            remaining=diff.summary())
                act = "reconciled_pending"
            return SnapshotReviewResult(self._load_snapshot(snapshot_id), diff, diff.clean, act)

    def takeover_candidate(self, snapshot_id: int, *, reason: str) -> AccountSnapshot:
        self._ensure_writable()
        with self._txn():
            reason = require_text(reason, "reason")
            snapshot_id = require_whole_int(snapshot_id, "snapshot_id", minimum=1)
        with self._audited_txn("takeover_candidate"):
            snap, base = self._check_candidate(snapshot_id)
            newest = self._q1("SELECT snapshot_id FROM acct_snapshots WHERE status = ?"
                              " ORDER BY as_of DESC, snapshot_id DESC LIMIT 1", SNAPSHOT_CANDIDATE)
            if newest is None or newest[0] != snapshot_id:
                raise AccountStateError(f"存在更新候选（{newest[0] if newest else '?'}），请先处理")
            diff = self._diff_against(
                base, snap.as_of, snap.cash_balance, snap.holdings, DEFAULT_CASH_TOLERANCE)
            if diff.clean:
                raise AccountStateError(f"候选快照 {snapshot_id} 已无差异，请改用 reconcile")
            tid = self._next_id("acct_takeovers", "takeover_id")
            djson = _json({
                "base_snapshot_id": base.snapshot_id, "base_as_of": base.as_of, "reason": reason,
                "cash": None if diff.cash is None else vars(diff.cash),
                "holdings": {s: {"expected": d.expected, "actual": d.actual}
                             for s, d in sorted(diff.holding_diffs.items())}})
            self._insert("acct_takeovers", takeover_id=tid, snapshot_id=snapshot_id,
                         as_of=snap.as_of, reason=reason, diff_json=djson, created_at=_now())
            for tbl in _FACT_TABLES:
                self._exec(f"UPDATE {tbl} SET superseded_by = ? WHERE superseded_by IS NULL"
                           " AND date > ? AND date <= ?", tid, base.as_of, snap.as_of)
            self._confirm_snap(snapshot_id, snap.as_of, "snapshot_takeover",
                               takeover_id=tid, reason=reason, diff=diff.summary())
            return self._load_snapshot(snapshot_id)

    def confirmed_snapshot(self) -> AccountSnapshot | None: return self._base_snapshot()
    def pending_candidates(self) -> list[AccountSnapshot]:
        return self.snapshots(status=SNAPSHOT_CANDIDATE)
    def snapshots(self, status: str | None = None) -> list[AccountSnapshot]:
        if status is not None and status not in {
                SNAPSHOT_CANDIDATE, SNAPSHOT_CONFIRMED, SNAPSHOT_EXPIRED}:
            raise AccountValidationError(f"非法快照状态过滤: {status!r}")
        return [self._load_snapshot(r[0]) for r in self._select(
            "acct_snapshots", "snapshot_id", "as_of, snapshot_id", status=status)]

    def record_fill(self, *, date, symbol, side, quantity, price, fee_commission: float = 0.0,
                    fee_tax: float = 0.0, fee_transfer: float = 0.0, fee_other: float = 0.0,
                    source, trade_id, plan_id: str = "", order_ref: str = "",
                    external: bool | None = None, note: str = "") -> FillRecord:
        self._ensure_writable()
        with self._txn():
            norm = _normalize_fill_row(dict(
                date=date, symbol=symbol, side=side, quantity=quantity, price=price,
                fee_commission=fee_commission, fee_tax=fee_tax, fee_transfer=fee_transfer,
                fee_other=fee_other, trade_id=require_text(trade_id, "trade_id"),
                plan_id=optional_text(plan_id, "plan_id"),
                order_ref=optional_text(order_ref, "order_ref"),
                note=optional_text(note, "note"), external=external), "record_fill")
        res = self._insert_fills(source, [norm], None, "fill_recorded")
        return res.fills[0] if res.fills else self._load_fill(source, norm["trade_id"])

    def import_fills(self, source: str, batch_id: str, rows, *, default_date=None,
                     note: str = "") -> ImportFillsResult:
        self._ensure_writable()
        with self._txn():
            source, batch_id = require_text(source, "source"), require_text(batch_id, "batch_id")
            note = optional_text(note, "note")
            dd = None if default_date is None else validate_date_format(
                default_date, "default_date")
            if not isinstance(rows, (list, tuple)):
                raise AccountValidationError(f"rows 必须为列表: {type(rows).__name__}")
            norm = []
            for idx, row in enumerate(rows, start=1):
                if not isinstance(row, dict):
                    raise AccountValidationError(f"第 {idx} 行非法: {row!r}")
                item = {**row, "date": dd if row.get("date") is None else row["date"],
                        "trade_id": (f"{batch_id}#r{idx}" if row.get("trade_id") is None
                                     else row["trade_id"])}
                norm.append(_normalize_fill_row(item, f"rows 第 {idx} 行"))
            batch = {"source": source, "batch_id": batch_id, "n_rows": len(norm),
                     "content_hash": _content_hash([_fill_canonical(r) for r in norm])}
        return self._insert_fills(source, norm, batch, "fills_batch_imported", note)

    def find_fill(self, source: str, trade_id: str) -> FillRecord | None:
        return self._one_dc(FillRecord, "acct_fills", _FILL_COLS, source=source, trade_id=trade_id)
    def fills(self, *, plan_id: str | None = None,
              order_ref: str | None = None) -> list[FillRecord]:
        return self._all_dc(FillRecord, "acct_fills", _FILL_COLS, "fill_id",
                            plan_id=plan_id, order_ref=order_ref)
    def correct_fill(self, *, target_source, target_trade_id, event_source, event_id,
                     date, fields, note: str = "") -> FillCorrection:
        self._ensure_writable()
        with self._audited_txn("fill_correction"):
            return self._correct(target_source, target_trade_id, event_source, event_id,
                                 date, CORRECTION, fields, note)
    def void_fill(self, *, target_source, target_trade_id, event_source, event_id,
                  date, reason: str) -> FillCorrection:
        self._ensure_writable()
        with self._audited_txn("fill_correction"):
            return self._correct(target_source, target_trade_id, event_source, event_id,
                                 date, VOID, {}, require_text(reason, "reason"))
    def fill_corrections(self) -> list[FillCorrection]:
        return self._rows_dc(FillCorrection, self._qa(f"{_CORR_SQL} ORDER BY c.correction_id"),
                             json_cols=(5,))

    def _record_simple(self, action, tbl, id_col, src, eid, store_cols, canon, vals, atype,
                       detail, sql_cols, cls):
        with self._audited_txn(action):
            base = self._require_base(action)
            if (ex := self._id_row(tbl, id_col, src, eid, ", ".join(store_cols))):
                if not _same_content(stored := dict(zip(store_cols, ex[2:])), canon):
                    raise _conflict(atype, (src, eid), stored, canon)
                return self._one_dc(cls, tbl, sql_cols, **{id_col: ex[0]})
            if tbl == "acct_share_adjustments":
                self._simulate(adj_extra=(canon["date"], canon["symbol"], canon["delta_shares"]))
            rid = self._next_id(tbl, id_col)
            self._insert(tbl, **{id_col: rid, **vals, "created_at": _now()})
            self._audit(f"{atype}_recorded", atype, rid, **detail,
                        pre_base=canon["date"] <= base.as_of)
            return self._one_dc(cls, tbl, sql_cols, **{id_col: rid})
    def record_cash_flow(self, *, date, category, amount, symbol: str = "", source,
                         event_id, note: str = "") -> CashFlow:
        self._ensure_writable()
        with self._txn():
            date, cat = validate_date_format(date, "date"), require_text(category, "category")
            if cat not in CASH_FLOW_CATEGORIES:
                raise AccountValidationError(f"非法现金流类别: {cat!r}")
            amt, sgn = _num(amount, f"{cat} amount"), _CATEGORY_SIGN[cat]
            if (sgn > 0 and amt <= 0) or (sgn < 0 and amt >= 0) or (sgn == 0 and amt == 0):
                raise AccountValidationError(f"{cat} 金额符号非法: {amt!r}")
            sym, note = optional_text(symbol, "symbol"), optional_text(note, "note")
            src, eid = require_text(source, "source"), require_text(event_id, "event_id")
        return self._record_simple(
            "record_cash_flow", "acct_cash_flows", "flow_id", src, eid,
            ("date", "category", "amount", "symbol"),
            dict(date=date, category=cat, amount=_r6(amt), symbol=sym, note=note),
            dict(date=date, category=cat, amount=amt, symbol=sym, source=src, event_id=eid,
                 note=note), "cash_flow", dict(category=cat, amount=amt, date=date), _CF_COLS,
            CashFlow)
    def record_share_adjustment(self, *, date, symbol, delta_shares, category,
                                reason: str, source, event_id) -> ShareAdjustment:
        self._ensure_writable()
        with self._txn():
            date, sym = validate_date_format(date, "date"), require_text(symbol, "symbol")
            if (delta := require_whole_int(delta_shares, "delta_shares")) == 0:
                raise AccountValidationError("delta_shares 不能为零")
            if (cat := require_text(category, "category")) not in SHARE_ADJ_CATEGORIES:
                raise AccountValidationError(f"非法股数调整类别: {cat!r}")
            reason = optional_text(reason, "reason")
            src, eid = require_text(source, "source"), require_text(event_id, "event_id")
        return self._record_simple(
            "record_share_adjustment", "acct_share_adjustments", "adj_id", src, eid,
            ("date", "symbol", "delta_shares", "category"),
            dict(date=date, symbol=sym, delta_shares=delta, category=cat),
            dict(date=date, symbol=sym, delta_shares=delta, category=cat, reason=reason,
                 source=src, event_id=eid), "share_adjustment",
            dict(symbol=sym, delta=delta, date=date), _SA_COLS, ShareAdjustment)

    def cash_flows(self) -> list[CashFlow]:
        return self._all_dc(CashFlow, "acct_cash_flows", _CF_COLS, "flow_id")
    def share_adjustments(self) -> list[ShareAdjustment]:
        return self._all_dc(ShareAdjustment, "acct_share_adjustments", _SA_COLS, "adj_id")

    def set_holding_policy(self, symbol: str, policy: str, *, reason: str = "",
                           expire_date=None, anchor_date=None, anchor_price=None) -> HoldingPolicy:
        self._ensure_writable()
        with self._txn():
            sym, pol = require_text(symbol, "symbol"), require_text(policy, "policy")
            if pol not in HOLDING_POLICIES:
                raise AccountValidationError(f"非法持仓政策: {pol!r}")
            reason = optional_text(reason, "reason")
            exp = None if expire_date is None else validate_date_format(expire_date, "expire_date")
            anc = None if anchor_date is None else validate_date_format(anchor_date, "anchor_date")
            prc = None if anchor_price is None else require_positive_price(
                anchor_price, "anchor_price")
            if pol == POLICY_MANAGED and (anc is None or exp is not None):
                raise AccountValidationError(f"{sym} managed 需显式 anchor_date"
                                             if anc is None else "managed 不支持 expire_date")
        with self._audited_txn("set_holding_policy"):
            self._exec("INSERT OR REPLACE INTO acct_holding_policies VALUES (?,?,?,?,?,?,?)",
                       sym, pol, reason, exp, anc, prc, _now())
            self._audit("policy_set", "holding", sym, policy=pol, reason=reason,
                        expire_date=exp, anchor_date=anc)
            return self.holding_policy(sym)

    def holding_policy(self, symbol: str) -> HoldingPolicy | None:
        return self._one_dc(HoldingPolicy, "acct_holding_policies", symbol=symbol)
    def effective_policy(self, symbol: str, on_date: str | None = None) -> str:
        if (p := self.holding_policy(symbol)) is None:
            return POLICY_OBSERVE
        if on_date is None:
            on_date = b.as_of if (b := self._base_snapshot()) is not None else "99999999"
        if p.expire_date and on_date >= p.expire_date and p.policy != POLICY_MANAGED:
            return POLICY_MANAGED if p.anchor_date else POLICY_OBSERVE
        return p.policy
    def effective_policies(self, on_date: str | None = None) -> dict:
        syms = {r[0] for r in self._select("acct_holding_policies", "symbol")}
        try:
            syms |= set(self.projection().holdings)
        except AccountStateError:
            pass
        return {s: self.effective_policy(s, on_date) for s in sorted(syms)}
    def projection(self, as_of: str | None = None) -> ProjectedState:
        return self._project(self._require_base("projection"),
                             None if as_of is None else validate_date_format(as_of, "as_of"))
    def equity(self, prices=None) -> EquityView:
        return self._equity_of(self.projection(), prices)

    def investment_pnl(self, *, opening_prices=None, closing_prices=None) -> PnLView:
        first = self._q1("SELECT snapshot_id FROM acct_snapshots WHERE status = ?"
                         " ORDER BY as_of, snapshot_id LIMIT 1", SNAPSHOT_CONFIRMED)
        if first is None:
            return PnLView(None, None, None, None, 0.0, None, False, ("no_confirmed_snapshot",))
        opening, reasons = self._load_snapshot(first[0]), []
        open_eq = opening.cash_balance
        if opening.holdings:
            hv = self._value_holdings(opening.holdings, opening_prices,
                                      "missing_opening_price", reasons)
            open_eq = opening.cash_balance + hv if hv is not None else None
        try:
            proj = self.projection()
            cv = self._equity_of(proj, closing_prices)
            reasons += [f"missing_closing_price:{s}" for s in cv.missing_prices]
            close_eq, close_as_of = cv.total, proj.projected_through
        except AccountStateError:
            close_eq, close_as_of = None, None
        reasons += [f"pending_candidate:{c.snapshot_id}" for c in self.pending_candidates()]
        reasons += [f"takeover_gap:{r[0]}" for r in self._select(
            "acct_takeovers", "snapshot_id", "takeover_id")]
        net_ext = self._scalar("SELECT COALESCE(SUM(amount), 0) FROM acct_cash_flows WHERE"
                               " superseded_by IS NULL AND category IN (?, ?)",
                               CASH_DEPOSIT, CASH_WITHDRAWAL, cast=float)
        pnl = (close_eq - open_eq - net_ext) if (
            open_eq is not None and close_eq is not None and not reasons) else None
        return PnLView(opening.as_of, close_as_of, open_eq, close_eq,
                       net_ext, pnl, not reasons, tuple(reasons))

    def takeovers(self) -> list[TakeoverRecord]:
        return self._all_dc(TakeoverRecord, "acct_takeovers", "*", "takeover_id")
    def audit_events(self, limit: int = 200) -> list[AuditEvent]:
        return self._rows_dc(AuditEvent, self._qa(
            "SELECT * FROM acct_audit ORDER BY event_seq DESC LIMIT ?", int(limit)))

    def status(self) -> LedgerStatus:
        pending = tuple(PendingCandidate(s.snapshot_id, s.as_of, s.source, s.import_id,
                                         self._load_diff(s.snapshot_id))
                        for s in self.pending_candidates())
        try:
            proj = self.projection()
        except AccountStateError:
            proj = None
        counts = {k: self._scalar(f"SELECT COUNT(*) FROM acct_{k}") for k in (
            "snapshots", "fills", "cash_flows", "share_adjustments",
            "fill_corrections", "takeovers")}
        counts["audit_events"] = self._scalar("SELECT COUNT(*) FROM acct_audit")
        return LedgerStatus(SCHEMA_VERSION, self.account_id, self.broker,
                            self._meta("created_at") or "", self._base_snapshot(),
                            pending, counts["takeovers"] > 0, counts["takeovers"], counts, proj)

    def _base_snapshot(self) -> AccountSnapshot | None:
        r = self._q1("SELECT snapshot_id FROM acct_snapshots WHERE status = ?"
                     " ORDER BY as_of DESC, snapshot_id DESC LIMIT 1", SNAPSHOT_CONFIRMED)
        return self._load_snapshot(r[0]) if r else None
    def _load_snapshot(self, sid: int) -> AccountSnapshot | None:
        if (r := self._select_one("acct_snapshots", _SNAP_COLS, snapshot_id=sid)) is None:
            return None
        hs = {h[0]: SnapshotHolding(h[0], int(h[1]), int(h[2]), h[3]) for h in self._select(
            "acct_snapshot_holdings", "symbol, shares, available, cost", snapshot_id=sid)}
        return AccountSnapshot(*r[:8], hs, *r[8:])
    def _diff_against(self, base: AccountSnapshot, as_of: str, cash: float,
                      holdings: dict, tolerance: float) -> SnapshotDiff:
        proj = self._project(base, as_of)
        delta = cash - proj.cash
        cd = CashDiff(proj.cash, cash, delta) if abs(delta) > tolerance else None
        hds = {s: HoldingDiff(s, e, a, a - e) for s in sorted(set(proj.holdings) | set(holdings))
               if (e := proj.holdings[s].shares if s in proj.holdings else 0)
               != (a := holdings[s].shares if s in holdings else 0)}
        return SnapshotDiff(cd, hds, tolerance)
    def _store_diff_rows(self, sid: int, diff: SnapshotDiff):
        rows = ([(sid, "cash", "", diff.cash.expected, diff.cash.actual)]
                if diff.cash is not None else []) + [
            (sid, "shares", s, d.expected, d.actual)
            for s, d in sorted(diff.holding_diffs.items())]
        if rows:
            self._conn.executemany("INSERT INTO acct_pending_diffs VALUES (?, ?, ?, ?, ?)", rows)
    def _load_diff(self, sid: int) -> SnapshotDiff:
        cash, hds = None, {}
        for kind, sym, exp, act in self._select(
                "acct_pending_diffs", "kind, symbol, expected, actual", snapshot_id=sid):
            if kind == "cash":
                cash = CashDiff(exp, act, act - exp)
            else:
                hds[sym] = HoldingDiff(sym, int(exp), int(act), int(act - exp))
        return SnapshotDiff(cash, hds)

    def _insert_fills(self, source: str, normalized: list[dict], batch: dict | None,
                      action: str, note: str = "") -> ImportFillsResult:
        source = require_text(source, "source")
        with self._audited_txn(action):
            base, skipped, to_ins = self._require_base("record_fill"), 0, []
            for row in normalized:
                if (ex := self._id_row("acct_fills", "fill_id", source, row["trade_id"],
                                       ", ".join(_FILL_STORE_COLS))):
                    stored, canon = dict(zip(_FILL_STORE_COLS, ex[2:])), _fill_canonical(row)
                    if not _same_content(stored, canon):
                        raise _conflict("fill", (source, row["trade_id"]), stored, canon)
                    skipped += 1
                else:
                    to_ins.append(row)
            if batch is not None and (brow := self._select_one(
                    "acct_import_batches", "content_hash",
                    source=batch["source"], batch_id=batch["batch_id"])):
                if brow[0] != batch["content_hash"]:
                    raise AccountConflictError(
                        f"导入批次 ({batch['source']}, {batch['batch_id']}) 内容不同")
                return ImportFillsResult(0, len(normalized), (), "idempotent_noop")
            if to_ins:
                self._simulate(fills_extra=to_ins)
            inserted, now = [], _now()
            for row in to_ins:
                self._insert("acct_fills", fill_id=self._next_id("acct_fills", "fill_id"),
                             source=source, created_at=now, **row)
                inserted.append(self._load_fill(source, row["trade_id"]))
                self._audit(action, "fill", f"{source}:{row['trade_id']}", date=row["date"],
                            symbol=row["symbol"], side=row["side"],
                            pre_base=row["date"] <= base.as_of, note=note)
            if batch is not None:
                self._insert("acct_import_batches", **batch, created_at=now)
                self._audit("fills_batch_imported", "batch",
                            f"{batch['source']}:{batch['batch_id']}",
                            appended=len(inserted), skipped=skipped)
            return ImportFillsResult(len(inserted), skipped, tuple(inserted), "imported")
    def _correct(self, tsrc, ttid, esrc, eid, date, kind, fields, note: str) -> FillCorrection:
        tsrc, ttid = require_text(tsrc, "target_source"), require_text(ttid, "target_trade_id")
        esrc, eid = require_text(esrc, "event_source"), require_text(eid, "event_id")
        date, note, checked = validate_date_format(date, "date"), optional_text(note, "note"), {}
        if kind == CORRECTION:
            if not isinstance(fields, dict) or not fields:
                raise AccountValidationError("correct_fill 需要非空 fields")
            if (bad := set(fields) - CORRECTION_FIELDS):
                raise AccountValidationError(f"修正字段不支持 {sorted(bad)}")
            validators = {"date": validate_date_format, "price": require_positive_price,
                          "quantity": lambda v, n: require_whole_int(v, n, 1)}
            checked = {k: validators.get(k, require_non_negative)(v, f"fields.{k}")
                       for k, v in fields.items()}
        fjson = json.dumps(dict(sorted(checked.items())), ensure_ascii=False)
        if (target := self._id_row("acct_fills", "fill_id", tsrc, ttid, "")) is None:
            raise AccountStateError(f"目标成交不存在: ({tsrc}, {ttid})")
        if (ex := self._id_row("acct_fill_corrections", "correction_id", esrc, eid,
                               "fill_id, kind, date, fields_json")):
            if ex[2:] != (target[0], kind, date, fjson):
                raise AccountConflictError(f"修正身份 ({esrc}, {eid}) 内容不同")
            cid = ex[0]
        else:
            self._simulate(patch=(tsrc, ttid, kind, checked if kind == CORRECTION else None))
            cid = self._next_id("acct_fill_corrections", "correction_id")
            self._insert("acct_fill_corrections", correction_id=cid, fill_id=target[0], kind=kind,
                         date=date, fields_json=fjson, source=esrc, event_id=eid,
                         note=note, created_at=_now())
            self._audit("fill_corrected" if kind == CORRECTION else "fill_voided", "fill",
                        f"{tsrc}:{ttid}", correction_id=cid, fields=fields)
        return self._row_dc(FillCorrection, self._q1(
            f"{_CORR_SQL} WHERE c.correction_id = ?", cid), json_cols=(5,))

    def _load_fill(self, source: str, trade_id: str) -> FillRecord:
        if (r := self.find_fill(source, trade_id)) is None:
            raise AccountStateError(f"成交不存在: ({source}, {trade_id})")
        return r
    def _load_facts(self) -> tuple:
        corrs: dict[int, list[tuple]] = {}
        for fid, k, fj in self._select("acct_fill_corrections", "fill_id, kind, fields_json",
                                       "correction_id"):
            corrs.setdefault(fid, []).append((k, fj))
        fills = []
        for row in self._select("acct_fills", _FILL_COLS, "fill_id"):
            rec = dict(zip(_FILL_KEYS, row))
            steps = corrs.get(rec["fill_id"], ())
            if rec["superseded_by"] is not None or any(k == VOID for k, _ in steps):
                continue
            for _, fj in steps:
                rec.update(json.loads(fj))
            fills.append(rec)
        return (sorted(fills, key=lambda r: (r["date"], r["fill_id"])),
                self._qa("SELECT date, amount FROM acct_cash_flows"
                         " WHERE superseded_by IS NULL ORDER BY flow_id"),
                self._qa("SELECT date, symbol, delta_shares FROM acct_share_adjustments"
                         " WHERE superseded_by IS NULL ORDER BY adj_id"))

    def _project(self, base: AccountSnapshot, as_of_limit: str | None = None) -> ProjectedState:
        return self._apply_facts(base, *self._load_facts(), as_of_limit)
    def _simulate(self, *, fills_extra=None, adj_extra=None, patch=None):
        base, (fills, flows, adjs) = self._require_base("projection"), self._load_facts()
        if fills_extra:
            nid = max((f["fill_id"] for f in fills), default=0) + 1
            fills = fills + [dict(r, fill_id=nid + i) for i, r in enumerate(fills_extra)]
        if adj_extra is not None:
            adjs = adjs + [adj_extra]
        if patch is not None:
            src, tid, kind, fields = patch
            fills = [({**f, **fields} if (f["source"] == src and f["trade_id"] == tid) else f)
                     for f in fills
                     if not (kind == VOID and f["source"] == src and f["trade_id"] == tid)]
        self._apply_facts(base, fills, flows, adjs)

    @staticmethod
    def _apply_facts(base: AccountSnapshot, fills: list, flows: list, adjustments: list,
                     as_of_limit: str | None = None) -> ProjectedState:
        cash, pre_base, through = base.cash_balance, 0, base.as_of
        hs = {s: ProjectedHolding(s, h.shares, (h.cost or 0.0) * h.shares, h.cost is not None)
              for s, h in base.holdings.items()}

        def in_win(date: str) -> bool:
            nonlocal pre_base, through
            if date <= base.as_of:
                pre_base += 1
                return False
            if as_of_limit is None or date <= as_of_limit:
                through = max(through, date)
                return True
            return False

        for f in sorted(fills, key=lambda r: (r["date"], r["fill_id"])):
            if not in_win(f["date"]):
                continue
            sym, qty, prc = f["symbol"], int(f["quantity"]), float(f["price"])
            fees, h = sum(float(f[k]) for k in _FEE_KEYS), hs.get(sym)
            if f["side"] == SIDE_BUY:
                cost = qty * prc + fees
                cash -= cost
                if h is None:
                    hs[sym] = ProjectedHolding(sym, qty, cost, True)
                else:
                    h.shares += qty
                    h.cost_amount += cost
                    h.cost_known = True
                if cash < -1e-9:
                    logger.warning("投影现金为负 %.2f（%s BUY %s）", cash, f["date"], sym)
            else:
                if (held := h.shares if h else 0) < qty:
                    raise AccountStateError(
                        f"投影不一致: {f['date']} SELL {sym} {qty} 超过投影持仓 {held}")
                cash += qty * prc - fees
                if h.cost_known and h.shares > 0:
                    h.cost_amount -= h.cost_amount * qty / h.shares
                h.shares -= qty
                if h.shares == 0:
                    del hs[sym]
        for date, amt in flows:
            if in_win(date):
                cash += float(amt)
        for date, sym, delta in adjustments:
            if not in_win(date):
                continue
            h = hs.get(sym)
            if (new_sh := (h.shares if h else 0) + int(delta)) < 0:
                raise AccountStateError(f"投影不一致: {date} {sym} 股数调整 {delta:+d} 后为负")
            if new_sh == 0:
                hs.pop(sym, None)
            elif h is None:
                hs[sym] = ProjectedHolding(sym, new_sh, cost_known=False)
            else:
                h.shares = new_sh
        return ProjectedState(base.snapshot_id, base.as_of, cash,
                              base.cash_available + (cash - base.cash_balance),
                              hs, through, pre_base)

    def _require_base(self, op: str) -> AccountSnapshot:
        if (base := self._base_snapshot()) is None:
            raise AccountStateError(f"{op} 需要已确认的账户快照基准")
        return base
    def _equity_of(self, proj: ProjectedState, prices) -> EquityView:
        if not proj.holdings:
            return EquityView(proj.cash, 0.0, proj.cash, ())
        reasons: list[str] = []
        hv = self._value_holdings(proj.holdings, prices, "", reasons)
        return (EquityView(proj.cash, None, None, tuple(r.lstrip(":") for r in reasons))
                if hv is None else EquityView(proj.cash, hv, proj.cash + hv, ()))
    @staticmethod
    def _value_holdings(holdings: dict, prices, prefix: str, reasons: list) -> float | None:
        if miss := (sorted(holdings) if prices is None
                    else [s for s in sorted(holdings) if s not in prices]):
            reasons.extend(f"{prefix}:{s}" for s in miss)
            return None
        return sum(h.shares * require_positive_price(prices[s], f"prices[{s}]")
                   for s, h in holdings.items())
    def _id_row(self, tbl: str, id_col: str, src: str, eid: str, extra: str):
        return self._select_one(tbl, f"{id_col}, source{', ' + extra if extra else ''}",
                                source=src, **{"trade_id" if tbl == "acct_fills"
                                               else "event_id": eid})
    def _audit(self, action: str, stype: str, sid, **detail):
        _insert_audit(self._conn, action, stype, str(sid), detail)
    def _audit_rejection(self, action: str, exc: LiveAccountError):
        if self.read_only or self._txn_depth > 0:
            return
        try:
            with self._txn():
                self._audit("input_rejected", "action", action,
                            error_code=exc.code, message=str(exc)[:2000])
        except duckdb.Error:
            logger.warning("拒绝审计写入失败: %s", action)

def _insert_audit(conn, action: str, stype: str, sid: str, detail: dict):
    seq = int(conn.execute("SELECT COALESCE(MAX(event_seq), 0) + 1 FROM acct_audit").fetchone()[0])
    conn.execute("INSERT INTO acct_audit VALUES (?, ?, 'user', ?, ?, ?, ?)",
                 (seq, _now(), action, stype, str(sid), _json(detail)))
def _parse_cash_input(cash, cash_balance, cash_available) -> tuple[float, float]:
    if cash is not None:
        if cash_balance is not None or cash_available is not None:
            raise AccountValidationError("cash 与 cash_balance/cash_available 互斥")
        bal = require_non_negative(cash, "cash")
        return bal, bal
    if cash_balance is None or cash_available is None:
        raise AccountValidationError("必须提供 cash 或 cash_balance+cash_available")
    bal = require_non_negative(cash_balance, "cash_balance")
    avail = require_non_negative(cash_available, "cash_available")
    if avail > bal:
        raise AccountValidationError(f"cash_available({avail}) 大于 cash_balance({bal})")
    return bal, avail
def _normalize_holdings(holdings, context: str) -> dict[str, SnapshotHolding]:
    if not isinstance(holdings, (list, tuple)):
        raise AccountValidationError(f"{context}: holdings 必须为列表（空仓传 []）")
    out: dict[str, SnapshotHolding] = {}
    for idx, row in enumerate(holdings, start=1):
        pfx = f"{context} holdings 第 {idx} 行"
        if not isinstance(row, (SnapshotHolding, dict)):
            raise AccountValidationError(f"{pfx}: 非法条目 {row!r}")
        d = vars(row) if isinstance(row, SnapshotHolding) else row
        sym = require_text(d.get("symbol"), f"{pfx} symbol")
        sh = require_whole_int(d.get("shares"), f"{pfx} shares", 1)
        av = sh if d.get("available") is None else require_whole_int(
            d["available"], f"{pfx} available", 0)
        cost = None if d.get("cost") is None else require_non_negative(d["cost"], f"{pfx} cost")
        if av > sh or sym in out:
            msg = f"available({av}) > shares({sh})" if av > sh else f"重复 symbol {sym}"
            raise AccountValidationError(f"{pfx}: {msg}")
        out[sym] = SnapshotHolding(sym, sh, av, cost)
    return out
def _normalize_fill_row(row: dict, context: str) -> dict:
    if (side := str(row.get("side", "")).strip().upper()) not in SIDES:
        raise AccountValidationError(f"{context} side 非法: {row.get('side')!r}")
    plan_id = optional_text(row.get("plan_id"), f"{context} plan_id")
    ext = (plan_id == "") if row.get("external") is None else row["external"]
    if not isinstance(ext, bool):
        raise AccountValidationError(f"{context} external 必须为布尔: {ext!r}")
    return {
        "date": validate_date_format(row.get("date"), f"{context} date"),
        "symbol": require_text(row.get("symbol"), f"{context} symbol"), "side": side,
        "quantity": require_whole_int(row.get("quantity"), f"{context} quantity", 1),
        "price": require_positive_price(row.get("price"), f"{context} price"),
        **{k: require_non_negative(0.0 if row.get(k) is None else row.get(k), f"{context} {k}")
           for k in _FEE_KEYS},
        "trade_id": require_text(row.get("trade_id"), f"{context} trade_id"), "plan_id": plan_id,
        "order_ref": optional_text(row.get("order_ref"), f"{context} order_ref"),
        "note": optional_text(row.get("note"), f"{context} note"), "external": ext}
def _fill_canonical(row: dict) -> dict:
    return {k: (_r6(row[k]) if (k == "price" or k in _FEE_KEYS) else row[k])
            for k in ("trade_id", "date", "symbol", "side", "quantity", "price",
                      *_FEE_KEYS, "plan_id", "order_ref", "note")}
