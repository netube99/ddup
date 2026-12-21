"""实盘 V2 计划层测试（docs/live_redesign.md §5；独立手算期望）。"""

import pytest

import research.live_account as la
import research.live_plan as lp

APPROX = pytest.approx


def _cfg(**kw):
    return lp.ExecutionConfig(**{**dict(max_positions=5, commission_rate=0.0, min_commission=0.0,
                                        stamp_tax_rate=0.0, transfer_fee_rate=0.0), **kw})


ZERO = _cfg()


def hold(sym, shares, price, policy=la.POLICY_MANAGED):
    return lp.HoldingView(sym, shares, shares * price, policy, avg_cost=price)


def draft_of(actions, conds=None, holdings=None, ref=None, cash=10000.0, res=0.0, blk=None,
             cfg=None):
    hs, rf = holdings or {}, ref or {}
    tot = cash + sum(h.value for h in hs.values())
    return lp.build_plan(actions, conds or {}, lp.AccountView(1, "20240105", hs, rf, tot),
                         lp.BudgetContext(cash, res, blk), cfg or ZERO)


def _by(d, kind):
    return [o for o in d.orders if o.kind == kind]


def _mk(actions=None, cash=10000.0):
    a = actions or {"buy": ["BBB"]}
    return draft_of(a, ref={s: 10.0 for s in set(a.get("buy") or [])}, cash=cash)


def _acc(store, draft, sid=1, sig="20240105", trd="20240108", exp=None):
    return store.accept_plan(draft, activation_id=1, snapshot_id=sid, signal_date=sig,
                             trade_date=trd, expiry_date=exp or trd,
                             decision_hash=draft.fingerprint())


def _rf(store, oid, qty, price=10.0, tid="f1", date="20240108", src="sim", **kw):
    return store.record_fill(oid, date=date, quantity=qty, price=price,
                             source=src, trade_id=tid, **kw)


def _ord(plan, sym=None, kind=None):
    if sym is not None:
        return next(o for o in plan.orders if o.symbol == sym)
    return next(o for o in plan.orders if o.kind == kind) if kind else plan.orders[0]


def _aaa(actions, conds=None):
    return draft_of(actions, conds, {"AAA": hold("AAA", 1000, 10.0)}, {"AAA": 10.0})


def _err(exc, fn, match=None):
    with pytest.raises(exc, match=match) as ei:
        fn()
    return ei.value


def _sub(store, actions=None, sym=None):
    plan = _acc(store, _mk(actions))
    oid = _ord(plan, sym).client_order_id
    store.record_submission(oid)
    return plan, oid


def _led_buy(ledger, qty, sym="BBB", price=10.0, tid="t1"):
    return ledger.record_fill(date="20240108", symbol=sym, side="BUY", quantity=qty,
                              price=price, source="manual", trade_id=tid)


@pytest.fixture()
def ledger(tmp_path):
    with la.AccountLedger.create(str(tmp_path / "plan.duckdb"),
                                 account_id="plan-acc", broker="test") as led:
        led.import_snapshot(as_of="20240105", source="broker", import_id="s1", cash=10000,
                            holdings=[{"symbol": "AAA", "shares": 1000, "available": 1000}])
        yield led


@pytest.fixture()
def store(ledger):
    return lp.PlanStore.attach(ledger)


class TestPlanning:
    def test_a09_equal_weight_fees_and_buffer(self):
        hs, rf = {"CCC": hold("CCC", 9000, 10.0)}, {"CCC": 10.0, "AAA": 10.0, "BBB": 10.0}
        buys = _by(draft_of({"buy": ["AAA", "BBB"]}, holdings=hs, ref=rf), lp.KIND_BUY)
        assert [o.symbol for o in buys] == ["AAA", "BBB"] and [o.planned_qty for o in buys] == [
            500, 500]
        assert [o.est_value for o in buys] == [APPROX(5000.0), APPROX(5000.0)]
        assert sum(o.est_value for o in buys) <= 10000.0 < 15000.0
        fb = _by(draft_of({"buy": ["AAA", "BBB"]}, holdings=hs, ref=rf,
                          cfg=lp.ExecutionConfig(max_positions=5)), lp.KIND_BUY)
        assert fb and sum(o.est_value + o.est_fees for o in fb) <= 10000.0 + 1e-9
        assert sum(o.budget_reserved for o in fb) <= 10000.0 + 1e-9
        bb = _by(draft_of({"buy": ["AAA"]}, ref={"AAA": 10.0},
                          cfg=_cfg(max_positions=1, cash_buffer=2000.0)), lp.KIND_BUY)
        assert len(bb) == 1 and bb[0].budget_reserved <= 8000.0 + 1e-9

    def test_a08_target_value_diff_clear_and_floor(self):
        d = draft_of({"target_value": {"AAA": 3000.0, "BBB": 0.0, "CCC": 5000.0}},
                     holdings={"AAA": hold("AAA", 500, 10.0), "BBB": hold("BBB", 450, 8.0)},
                     ref={"AAA": 10.0, "BBB": 8.0, "CCC": 10.0}, cash=6000.0)
        sells, buys = {o.symbol: o for o in _by(d, lp.KIND_SELL)}, {
            o.symbol: o for o in _by(d, lp.KIND_BUY)}
        assert (sells["AAA"].planned_qty, sells["AAA"].reason) == (200, "TARGET")
        assert sells["BBB"].planned_qty == 450 and sells["BBB"].detail["full_exit"] is True
        assert buys["CCC"].planned_qty == 500 and {o.symbol for o in d.orders} == {
            "AAA", "BBB", "CCC"}
        fs = _by(draft_of({"target_value": {"AAA": 1000.0}}, cash=0.0, ref={"AAA": 10.0},
                          holdings={"AAA": hold("AAA", 500, 10.0)}), lp.KIND_SELL)
        assert len(fs) == 1 and fs[0].planned_qty == 400

    def test_a13_tolerance_and_reduced_buy_after_skip(self):
        d = draft_of({"target_value": {"AAA": 5200.0}}, holdings={"AAA": hold("AAA", 500, 10.0)},
                     ref={"AAA": 10.0}, cfg=_cfg(position_tolerance=300.0))
        assert d.orders == () and any("容差" in s["reason"] for s in d.skipped)
        d1, d2, d3 = (draft_of({"buy": ["AAA"]}, ref={"AAA": 10.0}, cash=c)
                      for c in (10000.0, 6000.0, 3000.0))
        assert (_by(d1, lp.KIND_BUY)[0].planned_qty, _by(d2, lp.KIND_BUY)[0].planned_qty) == (
            200, 100)
        assert _by(d3, lp.KIND_BUY) == [] and any("不足" in s["reason"] for s in d3.skipped)

    def test_a10_weights_fees_lots_and_insufficient_lot(self):
        buys = _by(draft_of({"buy": ["AAA", "BBB"], "buy_weights": {"AAA": 0.5, "BBB": 0.3}},
                            holdings={"OLD": hold("OLD", 1000, 10.0)}, cash=8000.0,
                            ref={"OLD": 10.0, "AAA": 10.0, "BBB": 30.0},
                            cfg=_cfg(commission_rate=0.001, min_commission=5.0)), lp.KIND_BUY)
        assert sum(o.est_value + o.est_fees for o in buys) <= 8000.0 + 1e-9
        assert all(o.planned_qty % 100 == 0 for o in buys)
        d = draft_of({"buy": ["BBB"]}, ref={"BBB": 30.0}, cash=250.0)
        assert d.orders == () and any("不足" in s["reason"] for s in d.skipped)

    def test_a10_outstanding_reservation_reduces_spendable(self, ledger, store):
        _acc(store, _mk())
        assert (store.outstanding_reserved(), store.budget_context().spendable) == (
            APPROX(2000.0), APPROX(8000.0))
        assert _by(draft_of({"buy": ["CCC"]}, ref={"CCC": 10.0}, res=2000.0),
                   lp.KIND_BUY)[0].planned_qty == 200

    def test_pending_candidate_blocks_buys_not_sells(self, ledger, store):
        ledger.import_snapshot(as_of="20240108", source="broker", import_id="s2", cash=10000,
                               holdings=[{"symbol": "AAA", "shares": 1200, "available": 1200}])
        ctx = store.budget_context()
        d = draft_of({"buy": ["BBB"], "sell": ["AAA"]}, holdings={"AAA": hold("AAA", 1200, 10.0)},
                     ref={"AAA": 10.0, "BBB": 10.0}, blk=ctx.blocked_reason)
        assert ctx.blocked_reason is not None and ctx.spendable is None
        assert _by(d, lp.KIND_BUY) == [] and _by(d, lp.KIND_SELL)
        assert any("预算被阻止" in s["reason"] for s in d.skipped)

    def test_negative_cash_blocks_and_takeover_keeps_open(self, ledger, store):
        _led_buy(ledger, 1200)
        blk = store.budget_context().blocked_reason
        assert blk is not None and "负" in blk
        res = ledger.import_snapshot(
            as_of="20240109", source="broker", import_id="s3", cash=10000,
            holdings=[{"symbol": "AAA", "shares": 1000, "available": 1000},
                      {"symbol": "BBB", "shares": 1200, "available": 1200}])
        assert res.action == "stored_candidate"
        ledger.takeover_candidate(res.snapshot.snapshot_id, reason="转入")
        ctx = store.budget_context()
        pnl = ledger.investment_pnl(closing_prices={"AAA": 10.0, "BBB": 10.0})
        assert ctx.blocked_reason is None and ctx.spendable is not None
        assert not pnl.complete and any(r.startswith("takeover_gap:") for r in pnl.reasons)


class TestDependenciesPoliciesAndConditions:
    def test_a11_sell_before_buy_dependency_and_partial_release(self, ledger, store):
        d = draft_of({"sell": ["AAA"], "buy": ["BBB"]}, holdings={"AAA": hold("AAA", 1000, 10.0)},
                     ref={"AAA": 10.0, "BBB": 10.0}, cash=1000.0)
        bo0 = _by(d, lp.KIND_BUY)[0]
        assert len(_by(d, lp.KIND_SELL)) == 1 and bo0.planned_qty == 200
        assert bo0.budget_reserved == APPROX(1000.0) and sum(bo0.proceeds_alloc.values()) > 0
        plan = _acc(store, d)
        so, bo = _ord(plan, kind=lp.KIND_SELL), _ord(plan, kind=lp.KIND_BUY)
        g = lp.gate_order(store, bo.client_order_id)
        assert not g.allowed and "依赖" in g.reason
        store.record_submission(so.client_order_id)
        _rf(store, so.client_order_id, 400, tid="f1")
        assert lp.gate_order(store, bo.client_order_id).quantity == 100
        _rf(store, so.client_order_id, 600, tid="f2")
        g = lp.gate_order(store, bo.client_order_id)
        assert g.allowed and g.quantity == 200

    @pytest.mark.parametrize("sell_shares,qtys", [(None, []), (300, [700])])
    def test_a11_sell_adjusts_same_symbol_protections(self, sell_shares, qtys):
        act = {"sell": ["AAA"], **({"sell_shares": {"AAA": sell_shares}} if sell_shares else {})}
        d = _aaa(act, {"AAA": [{"type": "STOP_LOSS", "price": 9.0}]})
        ps = _by(d, lp.KIND_PROTECT)
        assert [p.planned_qty for p in ps] == qtys
        ws = d.warnings if not ps else ps[0].warnings
        assert any("撤销" in w or "缩减" in w for w in ws)

    def test_a12_policies_and_exit_only_constrain_orders(self):
        hs = {"MAN": hold("MAN", 500, 10.0, la.POLICY_MANAGED),
              "EXIT": hold("EXIT", 400, 10.0, la.POLICY_EXIT_ONLY),
              "OBS": hold("OBS", 600, 10.0, la.POLICY_OBSERVE)}
        d = draft_of({"sell": ["MAN", "EXIT", "OBS"], "buy": ["NEW"], "sell_shares": {"EXIT": 100}},
                     holdings=hs, ref={k: 10.0 for k in (*hs, "NEW")}, cash=5000.0,
                     cfg=_cfg(max_positions=3))
        sells = {o.symbol: o for o in _by(d, lp.KIND_SELL)}
        assert (sells["MAN"].planned_qty, sells["EXIT"].planned_qty) == (500, 100)
        assert "OBS" not in sells and _by(d, lp.KIND_BUY)
        assert all(any(t in w for w in d.warnings) for t in ("observe", "max_positions"))
        dx = draft_of({"target_value": {"EXIT": 8000.0}}, holdings={"EXIT": hs["EXIT"]},
                      ref={"EXIT": 10.0})
        assert dx.orders == () and any("exit_only" in w for w in dx.warnings)

    def test_a17_price_and_ml_exit_conditions(self):
        conds = {"AAA": [{"type": "STOP_LOSS", "price": 9.0},
                         {"type": "TAKE_PROFIT", "price": 12.0},
                         {"type": "TRAILING_TP", "price": 11.0}]}
        d = _aaa({}, conds)
        ps = _by(d, lp.KIND_PROTECT)
        assert [(o.reason, o.detail["trigger_price"]) for o in ps] == [
            ("STOP_LOSS", 9.0), ("TAKE_PROFIT", 12.0), ("TRAILING_TP", 11.0)]
        assert all(o.planned_qty == 1000 and o.detail["exclusive_group"] == "AAA" for o in ps)
        assert any("互斥" in w for w in d.warnings)
        sells = _by(draft_of({}, conds={"AAA": [{"type": "ML_EXIT", "model": "g", "score": 0.83}]},
                             holdings={"AAA": hold("AAA", 800, 10.0)},
                             ref={"AAA": 10.0}), lp.KIND_SELL)
        assert len(sells) == 1 and sells[0].reason == "ML_EXIT"
        assert sells[0].detail == {"model": "g", "score": 0.83} and sells[0].planned_qty == 800

    @pytest.mark.parametrize("is_buy,typ", [(False, "MY_COND"), (True, "MY_BUY")])
    def test_a17_unsupported_condition_raises(self, is_buy, typ):
        bc = {"buy_conditions": [{"symbol": "AAA", "type": typ, "price": 9.5, "value": 100}]}
        fn = (lambda: draft_of(bc, ref={"AAA": 10.0})) if is_buy else (
            lambda: _aaa({}, {"AAA": [{"type": typ, "price": 9.5, "custom": {"x": 1}}]}))
        err = _err(lp.UnsupportedConditionError, fn, typ)
        assert is_buy or "custom" in str(err)

    def test_a17_buy_conditions_translate_and_validate(self):
        en = {o.symbol: o for o in _by(draft_of({"buy_conditions": [
            {"symbol": "AAA", "type": "LIMIT_BUY", "price": 9.5, "value": 5000},
            {"symbol": "BBB", "type": "BREAKOUT_BUY", "price": 21.0, "shares": 300},
        ]}, ref={"AAA": 10.0, "BBB": 20.0}), lp.KIND_ENTRY_COND)}
        assert (en["AAA"].planned_qty, en["AAA"].ref_price) == (500, 9.5)
        assert (en["BBB"].planned_qty, en["BBB"].ref_price) == (300, 21.0)


class TestStoreAndExecution:
    def test_a14_accept_idempotent_conflict_and_stale(self, ledger, store):
        d = _mk()
        p1, p2 = _acc(store, d), _acc(store, d)
        assert p1.plan_id == p2.plan_id and len(store.orders(plan_id=p1.plan_id)) == 1
        assert store.outstanding_reserved() == APPROX(2000.0)
        _err(lp.PlanConflictError, lambda: _acc(store, draft_of({"buy": ["CCC"]}, ref={"CCC": 10})))
        _err(lp.PlanStateError, lambda: _acc(store, _mk(), sid=99), "账户版本")

    def test_supersede_keeps_inflight_orders(self, ledger, store):
        p1, _ = _sub(store, {"buy": ["BBB", "CCC"]}, "BBB")
        p2 = _acc(store, _mk({"buy": ["DDD"]}), sig="20240108", trd="20240109")
        r1 = store.plan(p1.plan_id)
        res = {o.symbol: o.budget_reserved for o in store.orders(plan_id=p1.plan_id)}
        assert r1.status == lp.PLAN_SUPERSEDED and store.plan(p2.plan_id).status == lp.PLAN_ACTIVE
        assert {o.symbol: o.status for o in r1.orders} == {
            "BBB": lp.ORDER_SUBMITTED, "CCC": lp.ORDER_EXPIRED}
        assert res["BBB"] > 0 and res["CCC"] == 0.0

    def test_a19_invalid_fills_rejected_atomically(self, ledger, store):
        _err(lp.PlanStateError, lambda: _rf(store, _ord(_acc(store, _mk())).client_order_id, 100))
        assert ledger.fills() == []
        _, oid = _sub(store)
        _err(lp.PlanValidationError, lambda: _rf(store, oid, 600), "超计划")
        _err(lp.PlanValidationError, lambda: _rf(
            store, oid, 200, price=12.0, execution_config=_cfg(price_deviation_limit=0.05)), "偏离")
        o = store.order(oid)
        assert not ledger.fills() and o.status == lp.ORDER_SUBMITTED and o.filled_qty == 0
        assert o.budget_reserved > 0

    def test_a24_linked_and_external_fills(self, ledger, store):
        _led_buy(ledger, 200, "XYZ", 5.0, tid="ext1")
        assert len(ledger.fills()) == 1 and ledger.fills()[0].external
        assert store.orders() == [] and store.plans() == []
        plan, oid = _sub(store)
        f, fills = _rf(store, oid, 200, fee_commission=5.0), ledger.fills(plan_id=plan.plan_id)
        assert f.status == lp.ORDER_FILLED and f.avg_fill_price == APPROX(10.0)
        assert f.budget_reserved == 0.0 and store.outstanding_reserved() == 0.0
        assert len(fills) == 1 and fills[0].order_ref == oid and not fills[0].external
        assert store.plan(plan.plan_id).status == lp.PLAN_COMPLETED
        _err(Exception, lambda: _rf(store, oid, 100))
        assert store.order(oid).filled_qty == 200

    def test_a18_partial_fill_then_cancel_remaining(self, ledger, store):
        plan, oid = _sub(store, {"buy": ["BBB", "CCC"]}, "BBB")
        assert _rf(store, oid, 100).status == lp.ORDER_PARTIAL
        assert store.plan(plan.plan_id).status == lp.PLAN_PARTIAL
        c = store.record_cancellation(oid, reason="撤单")
        assert c.status == lp.ORDER_CANCELLED and c.filled_qty == 100 and c.budget_reserved == 0.0

    def test_a18_timeout_unknown_query_recovery_no_blind_resubmit(self, ledger, store):
        plan = _acc(store, _mk())
        o = _ord(plan)
        ex = lp.SimulatedExecutor({o.client_order_id: {
            "status": "timeout",
            "query": {"status": "filled", "fills": [{"quantity": 200, "price": 10.05}]}}})
        out = ex.submit(o)
        got = lp.apply_execution(store, out, source="sim")[-1].status
        assert out.status == got == lp.ORDER_UNKNOWN
        _err(lp.PlanStateError, lambda: store.record_submission(o.client_order_id))
        q = ex.query(store.order(o.client_order_id))
        lp.apply_execution(store, q, source="sim", trade_date=plan.trade_date)
        res = store.order(o.client_order_id)
        assert q.status == res.status == lp.ORDER_FILLED and res.filled_qty == 200
        assert res.avg_fill_price == APPROX(10.05) and len(ledger.fills(plan_id=plan.plan_id)) == 1

    def test_a18_repeated_submit_and_simulator_outcomes(self, ledger, store):
        os_ = {o.symbol: o for o in _acc(store, _mk({"buy": ["BBB", "CCC"]})).orders}
        mx, bc, cc = lp.ManualExecutor(), os_["BBB"].client_order_id, os_["CCC"].client_order_id
        lp.apply_execution(store, mx.submit(os_["BBB"]), source="manual")
        lp.apply_execution(store, mx.submit(store.order(bc)), source="manual")
        assert len(store.orders()) == 2 and store.order(bc).status == lp.ORDER_SUBMITTED
        ex = lp.SimulatedExecutor({cc: {"status": "partial", "fills": [
            {"quantity": 120, "price": 10.0}, {"quantity": 60, "price": 10.02}]}})
        lp.apply_execution(store, ex.submit(os_["CCC"]), source="sim")
        p = store.order(cc)
        assert p.status == lp.ORDER_PARTIAL and p.filled_qty == 180
        assert p.avg_fill_price == APPROX((120 * 10.0 + 60 * 10.02) / 180)
        d0 = _ord(_acc(store, _mk({"buy": ["DDD"]}), sig="20240108", trd="20240109"))
        lp.apply_execution(store, lp.SimulatedExecutor({d0.client_order_id: {
            "status": "rejected", "reason": "涨停"}}).submit(d0), source="sim")
        rej = store.order(d0.client_order_id)
        assert rej.status == lp.ORDER_REJECTED and rej.budget_reserved == 0.0

    def test_manual_executor_instruction_sheet(self, ledger, store):
        plan = _acc(store, draft_of({"sell": ["AAA"], "buy": ["BBB"]},
                                    holdings={"AAA": hold("AAA", 1000, 10.0)},
                                    ref={"AAA": 10.0, "BBB": 10.0}))
        rows = lp.ManualExecutor().instruction_sheet(plan)
        assert {r["action"] for r in rows} == {"买入", "卖出"}
        assert all(r["client_order_id"].startswith(plan.plan_id) for r in rows)
        assert all("可卖数量" in n for r in rows for n in r["notes"][-1:])
        _err(lp.PlanStateError, lambda: lp.ManualExecutor().query(plan.orders[0]))

    def test_a19_duplicate_and_conflicting_trade_id(self, ledger, store):
        _, oid = _sub(store, {"buy": ["BBB", "CCC"]}, "BBB")
        r1, r2 = _rf(store, oid, 100, tid="T1"), _rf(store, oid, 100, tid="T1")
        assert r1.status == r2.status == lp.ORDER_PARTIAL and r1.filled_qty == r2.filled_qty == 100
        assert r2.budget_reserved > 0 and len(ledger.fills()) == 1
        assert ledger.projection().cash == APPROX(9000.0)
        for date, price in (("20240108", 11.0), ("20240109", 10.0)):
            _err(Exception, lambda d=date, p=price: _rf(store, oid, 100, price=p, tid="T1", date=d))
        assert store.order(oid).filled_qty == 100 and len(ledger.fills()) == 1

    def test_reaccept_cancel_expire_and_skip(self, ledger, store):
        d = _mk()
        store.cancel_plan(_acc(store, d).plan_id, reason="改主意")
        err = _err(lp.PlanStateError, lambda: _acc(store, d))
        assert "cancelled" in str(err) or "重建" in str(err)
        p = _acc(store, _mk({"buy": ["DDD"]}), sig="20240108", trd="20240109")
        assert store.outstanding_reserved() > 0
        assert [x.plan_id for x in store.expire_plans("20240110")] == [p.plan_id]
        assert store.plan(p.plan_id).status == lp.PLAN_EXPIRED and store.outstanding_reserved() == 0
        assert store.order(p.orders[0].client_order_id).status == lp.ORDER_EXPIRED
        kw = dict(activation_id=1, snapshot_id=1, signal_date="20240109", decision_hash="h")
        _err(Exception, lambda: store.skip_decision(**kw, reason=""))
        sp = store.skip_decision(**kw, reason="不调仓")
        assert (sp.status, sp.skip_reason) == (lp.PLAN_SKIPPED, "不调仓")
        assert store.skip_decision(**kw, reason="不调仓").plan_id == sp.plan_id
        _err(lp.PlanConflictError, lambda: _acc(store, _mk(), sig="20240109", trd="20240110"))

    def test_cancel_blocked_while_in_flight(self, ledger, store):
        plan, oid = _sub(store)
        _err(lp.PlanStateError, lambda: store.cancel_plan(plan.plan_id, reason="改主意"), "在途")
        store.record_cancellation(oid, reason="撤单")
        assert store.plan(plan.plan_id).status == lp.PLAN_CANCELLED

    @pytest.mark.parametrize("kw", [
        {"max_positions": 0}, {"cash_buffer": -1.0},
        {"price_deviation_limit": 0.0}, {"min_trade_amount": float("nan")}])
    def test_execution_config_validation(self, kw):
        _err(lp.PlanValidationError, lambda: lp.ExecutionConfig(**kw))

    def test_accept_validates_dates_and_budget(self, ledger, store):
        d = _mk()
        for s, t, e in (("20240108", "20240105", "20240109"), ("20240108", "20240109", "bad-date")):
            _err(lp.PlanValidationError, lambda s=s, t=t, e=e: _acc(store, d, sig=s, trd=t, exp=e))
        _acc(store, _mk({"buy": ["BBB"]}), sig="20240104", trd="20240105")
        big = draft_of({"buy": ["BBB"]}, ref={"BBB": 10.0}, cash=45000.0)
        assert sum(o.budget_reserved for o in big.orders) == APPROX(9000.0)
        _err(lp.PlanStateError, lambda: _acc(store, big))
