"""实盘 V2 账户层测试（docs/live_redesign.md §3；独立手算期望）。"""

import hashlib
import json
from pathlib import Path

import duckdb
import pytest

import research.live_account as la

APPROX = pytest.approx
AVE, ASE, ACE = la.AccountValidationError, la.AccountStateError, la.AccountConflictError
_S = {"symbol": "000001"}
_SENT_Q = "SELECT table_name FROM information_schema.tables WHERE table_name = 'plan_sentinel'"


def fact_dump(led: la.AccountLedger) -> dict:
    """事实表逻辑快照（排除拒绝审计表 acct_audit）。"""
    q = "SELECT table_name FROM information_schema.tables WHERE table_name LIKE 'acct_%' ORDER BY 1"
    return {n: led.connection.execute(f'SELECT * FROM "{n}"').fetchall()
            for (n,) in led.connection.execute(q).fetchall() if n != "acct_audit"}


def _h(sym, shares, avail=None, cost=None):
    return {"symbol": sym, "shares": shares, "available": avail, "cost": cost}


def _f(tid=None, date="20260106", sym="000001", side="BUY", qty=100, price=10.0, fee=0.0):
    r = {"date": date, "symbol": sym, "side": side, "quantity": qty, "price": price}
    return {**r, **({"fee_commission": fee} if fee else {}), **({"trade_id": tid} if tid else {})}


def _open(led, as_of="20260105", cash=10000.0, hs=None, iid="open-1", src="broker"):
    return led.import_snapshot(as_of=as_of, source=src, import_id=iid, cash=cash, holdings=hs or [])


def _imp(led, rows, batch="stmt-1", src="broker"):
    return led.import_fills(src, batch, rows)


def _rf(led, tid="T1", d="20260106", side="BUY", qty=100, px=10.0, sym="000001", src="broker"):
    return led.record_fill(date=d, symbol=sym, side=side, quantity=qty, price=px, source=src,
                           trade_id=tid)


def _flow(led, eid, amt, cat=la.CASH_DEPOSIT, date="20260106", src="bank", **kw):
    return led.record_cash_flow(date=date, category=cat, amount=amt, source=src, event_id=eid, **kw)


def _fix(led, target="B1", eid="fix-1", fields=None, date="20260108"):
    return led.correct_fill(target_source="broker", target_trade_id=target, event_source="broker",
                            event_id=eid, date=date, fields=fields or {"price": 11.0})


def _cand(led):
    _open(led)
    _imp(led, [_f("B1", fee=5)])
    return _open(led, "20260107", 9045, [_h("000001", 100)], "s2")


def _tx_db(path):
    led = la.AccountLedger.create(path, account_id="acc-c")
    _open(led, "20240603", src="manual", iid="s1")
    return led


def _err(exc, fn, match=None, led=None):
    dump = fact_dump(led) if led is not None else None
    with pytest.raises(exc, match=match) as ei:
        fn()
    assert dump is None or fact_dump(led) == dump
    return ei.value


def _sent(led, cols="plan_id VARCHAR", vals="('P1')"):
    led.connection.execute(f"CREATE TABLE plan_sentinel ({cols})")
    led.connection.execute(f"INSERT INTO plan_sentinel VALUES {vals}")


def _ro(path):
    return la.AccountLedger.open(path, read_only=True)


@pytest.fixture()
def lp(tmp_path):
    return str(tmp_path / "live.duckdb")


@pytest.fixture()
def led(lp):
    with la.AccountLedger.create(lp, account_id="acc-1", broker="test-broker") as obj:
        yield obj


BAD_SNAP = [
    {"cash": float("nan")}, {"cash": float("inf")}, {"cash": -100}, {"cash_balance": 100},
    {"cash": 100, "cash_balance": 100}, {"cash_balance": 100, "cash_available": 200},
    {"cash_balance": 100, "cash_available": -1}, {"holdings": None}, {"holdings": "empty"},
    *({"holdings": r} for r in (
        [{**_S, "shares": 100.5}], [{**_S, "shares": True}], [{**_S, "shares": 0}],
        [{**_S, "shares": -5}], [{**_S, "shares": 100, "available": 200}],
        [{**_S, "shares": 100}, {**_S, "shares": 200}], [{"symbol": "", "shares": 100}],
        [{**_S, "shares": 100, "cost": -1}])),
    {"as_of": "2026-01-05"}, {"as_of": "20260230"}, {"as_of": "2026010"}, {"source": " "}]
BAD_FILL = [_f(price=float("nan")), _f(price=-10), _f(qty=0), _f(qty=10.5),
            _f(side="HOLD"), _f(sym=123), _f(date="2026/01/06"), _f(fee=-5)]
BAD_DB = [
    ("v1", ("CREATE TABLE ledger_meta (key VARCHAR, value VARCHAR);"
            "INSERT INTO ledger_meta VALUES ('schema_version', '1');"
            "CREATE TABLE ledger_fills (id BIGINT, date VARCHAR)",), "V1", True),
    ("foreign", ("CREATE TABLE runs (run_id INTEGER)",), "不是实盘 V2 账本库", False),
    ("sqlite", None, None, False)]


class TestOpeningAndIdempotency:
    def test_a01_midaccount_opening_and_unknown_anchor(self, led):
        res = _open(led, hs=[_h("000001", 300, 200, 9.5), _h("600519", 100)])
        snap, st, proj = res.snapshot, led.status(), led.projection()
        h = snap.holdings["000001"]
        assert res.confirmed and res.action == "opening_confirmed" and st.pending == ()
        assert snap.as_of == "20260105" and (h.shares, h.available) == (300, 200)
        assert h.cost == APPROX(9.5) and st.confirmed_snapshot.snapshot_id == snap.snapshot_id
        assert proj.cash == APPROX(10000.0) and proj.holdings["000001"].shares == 300
        assert set(h.__dict__) == {"symbol", "shares", "available", "cost"}
        assert led.holding_policy("000001") is None
        assert led.effective_policy("000001") == la.POLICY_OBSERVE
        _err(AVE, lambda: led.set_holding_policy("000001", la.POLICY_MANAGED, reason="x"), "anchor")
        assert led.effective_policy("000001") == la.POLICY_OBSERVE
        led.set_holding_policy("000001", la.POLICY_MANAGED, reason="补", anchor_date="20250901")
        assert led.effective_policy("000001") == la.POLICY_MANAGED

    def test_a02_readonly_open_unchanged_and_rejects_writes(self, led, lp):
        _open(led, hs=[_h("000001", 100)])
        _flow(led, "dep1", 1000)
        dump = fact_dump(led)
        led.close()
        h0 = hashlib.sha256(Path(lp).read_bytes()).hexdigest()
        with _ro(lp) as ro:
            v = ro.investment_pnl(opening_prices={"000001": 10.0}, closing_prices={"000001": 10.0})
            assert ro.account_id == "acc-1" and ro.status().confirmed_snapshot is not None
            assert ro.status().projected.cash == APPROX(11000.0)
            assert v.complete and v.investment_pnl == APPROX(0.0)
            for fn in (lambda: _open(ro, "20260106", iid="s2"), lambda: _flow(ro, "x", 1)):
                _err(la.AccountStateError, fn)
        assert hashlib.sha256(Path(lp).read_bytes()).hexdigest() == h0
        with la.AccountLedger.open(lp) as reo:
            assert fact_dump(reo) == dump

    def test_a03_snapshot_idempotent_and_conflict(self, led):
        hs = [_h("000001", 100)]
        r1 = _open(led, hs=hs)
        dump, r2 = fact_dump(led), _open(led, hs=hs)
        assert r2.action == "idempotent_noop" and fact_dump(led) == dump
        assert r2.snapshot.snapshot_id == r1.snapshot.snapshot_id
        assert _err(ACE, lambda: _open(led, cash=10500, hs=hs), "内容不同", led).code == "conflict"

    def test_a03_fill_batch_idempotent_and_reorder_conflict(self, led):
        _open(led)
        a, b = _f(fee=5), _f(sym="600519", qty=10, price=500.0)
        r1, r2 = _imp(led, [a, b]), _imp(led, [a, b])
        assert (r1.appended, r1.skipped, r2.appended, r2.skipped) == (2, 0, 0, 2)
        assert r2.action == "idempotent_noop" and len(led.fills()) == 2
        assert led.projection().cash == APPROX(3995.0)
        _err(la.AccountConflictError, lambda: _imp(led, [_f(price=10.5, fee=5), b]))
        _err(la.AccountConflictError, lambda: _imp(led, [b, a]))

    def test_a03_trade_id_dedup_and_conflict(self, led):
        _open(led)
        _imp(led, [_f("T1"), _f("T2")])
        assert [f.trade_id for f in led.fills()] == ["T1", "T2"]
        assert led.projection().holdings["000001"].shares == 200
        _err(ACE, lambda: _imp(led, [_f("T1", price=11.0)], "stmt-2"), "T1", led)
        res = _imp(led, [_f("T1")], "stmt-2")
        assert (res.appended, res.skipped) == (0, 1) and len(led.fills()) == 2


class TestFlowsPnlAndReconcile:
    def test_a04_flows_idempotent_signs_and_not_pnl(self, led):
        _open(led)
        for e, a, c, m in (("x1", -100, la.CASH_DEPOSIT, None),
                           ("x2", 100, la.CASH_WITHDRAWAL, None), ("x3", 100, "adjust", "类别")):
            _err(AVE, lambda e=e, a=a, c=c: _flow(led, e, a, c), m)
        assert not led.cash_flows() and len({_flow(led, "d1", 1000).flow_id for _ in (0, 1)}) == 1
        _err(ACE, lambda: _flow(led, "d1", 2000))
        v1 = led.investment_pnl()
        assert led.projection().cash == APPROX(11000.0) and v1.complete
        assert (v1.investment_pnl, v1.net_external_flows) == (APPROX(0.0), APPROX(1000.0))
        _flow(led, "wd-1", -500, la.CASH_WITHDRAWAL, "20260107")
        v2 = led.investment_pnl()
        assert v2.complete and v2.investment_pnl == 0.0 and led.projection().cash == APPROX(10500.0)

    def test_a05_roundtrip_and_partial_pnl(self, led):
        _open(led)
        _imp(led, [_f("B1", fee=5)])
        vp = led.investment_pnl(closing_prices={"000001": 10.5})
        assert vp.complete and (vp.closing_equity, vp.investment_pnl) == (APPROX(10045), APPROX(45))
        _imp(led, [_f("S1", "20260107", side="SELL", price=12.0, fee=5)], "stmt-2")
        p, v = led.projection(), led.investment_pnl()
        assert p.cash == APPROX(10190.0) and p.holdings == {} and v.complete
        assert (v.investment_pnl, v.net_external_flows, v.opening_equity, v.closing_equity) == (
            APPROX(190.0), APPROX(0.0), APPROX(10000.0), APPROX(10190.0))

    def test_a06_candidate_then_reconcile_confirms(self, led):
        res, pend = _cand(led), led.status().pending
        v = led.investment_pnl(closing_prices={"000001": 10.0})
        assert res.action == "stored_candidate" and not res.confirmed
        assert res.diff.cash.delta == APPROX(50.0) and res.diff.holding_diffs == {}
        assert led.confirmed_snapshot().as_of == "20260105" and len(pend) == 1
        assert led.projection().cash == APPROX(8995.0) and pend[0].diff.cash.delta == APPROX(50.0)
        assert not v.complete and f"pending_candidate:{pend[0].snapshot_id}" in v.reasons
        _flow(led, "div-1", 50, la.CASH_DIVIDEND, src="broker")
        rev = led.reconcile_candidate(res.snapshot.snapshot_id)
        v2 = led.investment_pnl(closing_prices={"000001": 10.0})
        assert rev.confirmed and rev.action == "reconciled_confirmed"
        assert led.confirmed_snapshot().as_of == "20260107" and led.status().pending == ()
        assert led.projection().cash == APPROX(9045.0) and v2.complete and v2.investment_pnl == 45.0

    def test_a06_takeover_leaves_audit_and_gap(self, led):
        sid = _cand(led).snapshot.snapshot_id
        assert led.takeover_candidate(sid, reason="缺交割单").status == "confirmed"
        to, d = led.takeovers()[0], json.loads(led.takeovers()[0].diff_json)
        assert (d["cash"]["expected"], d["cash"]["actual"], d["reason"]) == (
            APPROX(8995.0), APPROX(9045.0), "缺交割单")
        assert "snapshot_takeover" in [e.action for e in led.audit_events()]
        assert led.fills()[0].superseded_by == to.takeover_id
        p, v = led.projection(), led.investment_pnl(closing_prices={"000001": 10.0})
        assert p.cash == APPROX(9045.0) and p.holdings["000001"].shares == 100
        assert led.status().history_incomplete and not v.complete and v.investment_pnl is None
        assert v.opening_equity == APPROX(10000.0) and f"takeover_gap:{sid}" in v.reasons

    def test_a06_takeover_and_reconcile_guards(self, led):
        _err(ASE, lambda: led.reconcile_candidate(_open(led).snapshot.snapshot_id))
        _imp(led, [_f("B1", fee=5)])
        sid = _open(led, "20260107", 9045, [_h("000001", 100)], "s2").snapshot.snapshot_id
        _err(AVE, lambda: led.takeover_candidate(sid, reason="  "))
        newer = _open(led, "20260108", 9045, [_h("000001", 100)], "s3")
        assert newer.action == "stored_candidate"
        _err(ASE, lambda: led.takeover_candidate(sid, reason="x"), "更新候选")
        led.takeover_candidate(newer.snapshot.snapshot_id, reason="最新")
        st = {s.snapshot_id: s.status for s in led.snapshots()}
        assert (st[sid], st[newer.snapshot.snapshot_id]) == ("expired", "confirmed")

    def test_a07_dividend_tax_and_share_adjustment(self, led):
        _open(led, cash=5000, hs=[_h("000001", 100, 100, 10.0)])
        _flow(led, "div-1", 100, la.CASH_DIVIDEND, src="broker", symbol="000001")
        _flow(led, "tax-1", -5, la.CASH_TAX, src="broker")
        kw = dict(date="20260110", symbol="000001", delta_shares=100, source="broker",
                  category=la.SHARE_ADJ_CORPORATE_ACTION, reason="10送10", event_id="adj-1")
        assert led.record_share_adjustment(**kw).adj_id == led.record_share_adjustment(**kw).adj_id
        res = _open(led, "20260112", 5095, [_h("000001", 200)], "s2")
        v = led.investment_pnl(opening_prices={"000001": 10.0}, closing_prices={"000001": 5.2})
        assert led.projection().holdings["000001"].shares == 200 and not led.fills()
        assert res.confirmed and v.complete and not v.net_external_flows and v.investment_pnl == 135


class TestValidationCorrectionsAndPolicies:
    @pytest.mark.parametrize("ov", BAD_SNAP)
    def test_a20_invalid_snapshot_inputs_rejected(self, led, ov):
        base = {"as_of": "20260105", "source": "broker", "import_id": "s1", "holdings": []}
        _err(AVE, lambda: led.import_snapshot(
            **{**base, **({} if "cash_balance" in ov else {"cash": 10000}), **ov}), led=led)
        assert led.confirmed_snapshot() is None

    @pytest.mark.parametrize("row", BAD_FILL)
    def test_a20_invalid_fill_rows_rejected(self, led, row):
        _open(led)
        assert _err(AVE, lambda: _imp(led, [row], "bad-1"), led=led) and led.fills() == []

    def test_a20_missing_create_exists_and_unknown_schema(self, led, lp, tmp_path):
        miss = tmp_path / "nope.duckdb"
        for ro in (False, True):
            _err(la.LedgerPathError, lambda: la.AccountLedger.open(str(miss), read_only=ro))
        assert not miss.exists()
        _err(ACE, lambda: la.AccountLedger.create(lp, account_id="acc-2"), "已存在")
        _open(led)
        led.connection.execute("UPDATE acct_meta SET value = '99' WHERE key = 'schema_version'")
        led.close()
        _err(la.LedgerSchemaError, lambda: la.AccountLedger.open(lp), "99")

    @pytest.mark.parametrize("name,sqls,match,chk", BAD_DB)
    def test_a20_bad_db_file_rejected(self, tmp_path, name, sqls, match, chk):
        p = tmp_path / f"{name}.duckdb"
        if sqls is None:
            p.write_bytes(b"SQLite format 3\x00" + b"\x00" * 128)
        else:
            with duckdb.connect(str(p)) as conn:
                for sql in sqls:
                    conn.execute(sql)
        h0 = hashlib.sha256(p.read_bytes()).hexdigest() if chk else None
        _err(la.LedgerSchemaError, lambda: la.AccountLedger.open(str(p)), match)
        assert not chk or hashlib.sha256(p.read_bytes()).hexdigest() == h0

    def test_atomic_batch_rollback_and_usable(self, led):
        _open(led)
        _err(AVE, lambda: _imp(led, [_f(price=float("nan"))], "bad-1"))
        _err(AVE, lambda: _imp(led, [_f("T1"), _f("T2", price=float("inf"))], "bad"))
        cnt = led.connection.execute("SELECT COUNT(*) FROM acct_import_batches").fetchone()[0]
        assert led.fills() == [] and led.status().counts["fills"] == 0 and cnt == 0
        _imp(led, [_f("OK1")], "ok-1")
        assert led.projection().cash == APPROX(9000.0)

    def test_oversell_batch_and_single_rejected_with_diagnosis(self, led):
        _open(led, hs=[_h("000001", 100)])
        _err(ASE, lambda: _imp(led, [_f("S1", side="SELL"), _f("S2", side="SELL", qty=50)], "over"),
             "超过投影持仓")
        assert led.fills() == [] and led.projection().holdings["000001"].shares == 100
        _err(ASE, lambda: _rf(led, "S9", side="SELL", qty=200), "000001")
        rejs = [e for e in led.audit_events() if e.action == "input_rejected"
                and e.subject_id == "fill_recorded"]
        assert not led.fills() and any("200" in json.loads(e.detail_json)["message"] for e in rejs)

    def test_correction_and_void_keep_history(self, led):
        _open(led)
        _err(AVE, lambda: _fix(led, fields={"symbol": "600519"}), "不支持")
        _err(ASE, lambda: _fix(led, target="ghost", eid="fix-2"))
        _imp(led, [_f("B1", fee=5)])
        assert _fix(led).correction_id == _fix(led).correction_id
        _err(ACE, lambda: _fix(led, fields={"price": 12.0}))
        proj, c = led.projection(), led.fill_corrections()[0]
        assert proj.cash == APPROX(8895.0) and proj.holdings["000001"].cost_amount == APPROX(1105.0)
        assert led.fills()[0].price == APPROX(10.0) and c.fields == {"price": 11.0}
        assert c.target_trade_id == "B1"
        led.void_fill(target_source="broker", target_trade_id="B1", event_source="broker",
                      event_id="void-1", date="20260108", reason="重发")
        assert led.projection().cash == APPROX(10000.0) and led.projection().holdings == {}
        assert len(led.fills()) == 1 and led.fill_corrections()[-1].kind == "void"

    def test_policy_expiry_and_observe_equity(self, led):
        _open(led, cash=5000, hs=[_h("000001", 100), _h("600519", 10)])
        assert led.effective_policy("000001") == la.POLICY_OBSERVE
        assert led.equity({"000001": 11.0, "600519": 10.0}).total == APPROX(6200.0)
        led.set_holding_policy("000001", la.POLICY_EXIT_ONLY, reason="r",
                               expire_date="20260201", anchor_date="20250901")
        led.set_holding_policy("600519", la.POLICY_OBSERVE, reason="o", expire_date="20260201")
        assert led.effective_policies("20260131") == {
            "000001": la.POLICY_EXIT_ONLY, "600519": la.POLICY_OBSERVE}
        assert (led.effective_policy("000001", "20260201"), led.effective_policy(
            "600519", "20260201")) == (la.POLICY_MANAGED, la.POLICY_OBSERVE)
        _err(AVE, lambda: led.set_holding_policy("000001", la.POLICY_MANAGED, reason="x",
                                                 anchor_date="20250901", expire_date="20260301"))

    def test_pre_base_regression_metadata_and_cash_only(self, led):
        st = led.status()
        assert (led.account_id, led.broker) == ("acc-1", "test-broker")
        assert st.schema_version == la.SCHEMA_VERSION and st.counts["snapshots"] == 0
        for fn in (lambda: _rf(led), lambda: _flow(led, "d1", 100),
                   lambda: _imp(led, [_f()], "b1"), led.projection):
            _err(la.AccountStateError, fn)
        v0 = led.investment_pnl()
        assert not v0.complete and v0.investment_pnl is None
        assert v0.reasons == ("no_confirmed_snapshot",)
        hs = [_h("000001", 100)]
        s = _open(led, cash=8000, hs=hs).snapshot
        v, eq = led.investment_pnl(), led.equity()
        assert (s.cash_balance, s.cash_available) == (APPROX(8000.0), APPROX(8000.0))
        assert not v.complete and v.investment_pnl is None and eq.total is None
        assert {"missing_opening_price:000001", "missing_closing_price:000001"} <= set(v.reasons)
        assert eq.missing_prices == ("000001",)
        _err(AVE, lambda: _open(led, "20260104", iid="s0"), "早于")
        full = led.import_snapshot(as_of="20260106", source="broker", import_id="s2",
                                   cash_balance=8000, cash_available=6000, holdings=hs)
        fill, p = _rf(led, "OLD1", "20260106"), led.projection()
        assert full.confirmed and full.snapshot.cash_available == APPROX(6000.0)
        assert fill.fill_id > 0 and p.cash == 8000.0 and p.holdings["000001"].shares == 100
        assert p.pre_base_fact_count == 1


class TestComposableTransactions:
    def test_composable_transaction_repro_and_nested(self):
        with _tx_db(":memory:") as led, led.transaction(), led.transaction():
            _rf(led, "t1", "20240604", sym="000001.SZ", src="manual")
            _flow(led, "d1", 100, date="20240604")
            assert led.projection().cash == APPROX(9100.0) and len(led.fills()) == 1

    def test_composable_transaction_sentinel_and_fill_commit_together(self, lp):
        with _tx_db(lp) as led, led.transaction():
            _sent(led, "id VARCHAR, status VARCHAR", "('P1', 'accepted')")
            _rf(led, "t1", "20240604", src="manual")
        with _ro(lp) as ro:
            assert ro.connection.execute("SELECT * FROM plan_sentinel").fetchall() == [
                ("P1", "accepted")]
            assert len(ro.fills()) == 1 and ro.projection().cash == APPROX(9000.0)

    def test_composable_transaction_failure_rolls_back_all(self, lp):
        with _tx_db(lp) as led:
            with pytest.raises(la.AccountStateError, match="超过投影持仓"), led.transaction():
                _sent(led)
                _rf(led, "t1", "20240604", src="manual")
                _rf(led, "t2", "20260605", side="SELL", qty=200, src="manual")
            assert led.fills() == [] and not led.connection.execute(_SENT_Q).fetchall()
            assert led.projection().cash == APPROX(10000.0)
        with _ro(lp) as ro:
            assert ro.fills() == [] and ro.projection().cash == APPROX(10000.0)

    def test_composable_transaction_nested_exception_caught_no_partial(self, lp):
        with _tx_db(lp) as led:
            with pytest.raises(la.AccountStateError, match="rollback-only"), led.transaction():
                _sent(led)
                with pytest.raises(la.AccountStateError):
                    _imp(led, [_f("ok1", "20240604"), _f("bad1", "20240605", side="SELL", qty=300)],
                         "b1", "manual")
                _flow(led, "d1", 500, date="20240606")
            assert led.fills() == [] and led.cash_flows() == []
            assert not led.connection.execute(_SENT_Q).fetchall() and led.projection().cash == 10000
            with led.transaction():
                _flow(led, "d2", 200, date="20240607")
            assert led.projection().cash == APPROX(10200.0)
        with _ro(lp) as ro:
            assert ro.fills() == [] and len(ro.cash_flows()) == 1

    def test_transaction_rejected_on_readonly(self, led, lp):
        _open(led)
        led.close()
        with _ro(lp) as ro, pytest.raises(ASE), ro.transaction():
            pass

    def test_caught_nested_failure_aborts_outer_transaction(self):
        with _tx_db(":memory:") as led:
            led.connection.execute("CREATE TABLE sentinel(n INTEGER)")

            def chk(m, fn, match=None):
                with pytest.raises(la.AccountStateError, match=match), led.transaction():
                    led.connection.execute(f"INSERT INTO sentinel VALUES ({m})")
                    try:
                        fn()
                    except (ValueError, la.AccountStateError, la.AccountValidationError):
                        pass
                assert led.connection.execute("SELECT * FROM sentinel").fetchall() == []

            def boom():
                with led.transaction():
                    led.connection.execute("INSERT INTO sentinel VALUES (2)")
                    raise ValueError("boom")

            for args in ((1, boom, "嵌套"),
                         (3, lambda: _rf(led, "s9", "20240604", "SELL", 999, src="manual")),
                         (4, lambda: _flow(led, "bad-date", 100, date="2026/01/01"))):
                chk(*args)
            with led.transaction():
                led.connection.execute("INSERT INTO sentinel VALUES (7)")
            assert led.connection.execute("SELECT * FROM sentinel").fetchall() == [(7,)]
