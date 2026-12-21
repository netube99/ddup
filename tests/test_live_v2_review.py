"""实盘 V2 独立回归；全部使用临时账本与手算期望。"""

import pytest

import research.live_plan as lp
from research.live import import_statement
from research.live_account import AccountLedger, AccountValidationError


@pytest.fixture()
def ledger(tmp_path):
    with AccountLedger.create(str(tmp_path / "review.duckdb"), account_id="review") as led:
        yield led


@pytest.mark.parametrize("opening", [True, False])
def test_statement_failure_rolls_back_all_facts(ledger, opening):
    if not opening:
        import_statement(ledger, {"date": "20240105", "cash": 10000, "holdings": []})
    before = ledger.status().counts.copy()
    bad = {"symbol": "AAA", "side": "BUY", "quantity": 0, "price": 10, "trade_id": "x"}
    with pytest.raises(AccountValidationError):
        import_statement(ledger, {"date": "20240108", "cash": 11000, "holdings": [],
                                  "cash_flows": [{"category": "deposit", "amount": 1000}],
                                  "fills": [bad]})
    assert ledger.status().counts == before and ledger.cash_flows() == []
    assert (ledger.confirmed_snapshot() is None) if opening else (ledger.projection().cash == 10000)


_SA = {"symbol": "AAA", "category": "corporate_action", "reason": "送股"}


@pytest.mark.parametrize("ov", [
    {"holdings": [{"symbol": "AAA", "shares": 100.5}]},
    {"holdings": [{"symbol": "AAA", "shares": 100, "available": 99.5}]},
    {"holdings": [{"symbol": "AAA", "shares": True}]}, {"cash": True},
    {"share_adjustments": [{**_SA, "delta_shares": 1.5}]},
    {"share_adjustments": [{**_SA, "delta_shares": True}]}])
def test_statement_rejects_lossy_numeric_coercion(ledger, ov):
    base = {"date": "20240105", "cash": 10000,
            "holdings": [{"symbol": "AAA", "shares": 100, "available": 100}]}
    with pytest.raises(AccountValidationError):
        import_statement(ledger, {**base, **ov})
    assert ledger.confirmed_snapshot() is None


@pytest.mark.parametrize("buy_price,buy_fee,final_qty", [(10, 0, 100), (10, 20, 0), (11, 0, 0)])
def test_dependency_budget_is_consumed_by_partial_buy(ledger, buy_price, buy_fee, final_qty):
    ledger.import_snapshot(as_of="20240105", source="broker", import_id="s1", cash=1000,
                           holdings=[{"symbol": "AAA", "shares": 1000}])
    st, cfg = lp.PlanStore.attach(ledger), lp.ExecutionConfig(
        max_positions=5, commission_rate=0, min_commission=0, stamp_tax_rate=0, transfer_fee_rate=0)
    acct = lp.AccountView(1, "20240105", {"AAA": lp.HoldingView("AAA", 1000, 10000, "managed")},
                          {"AAA": 10, "BBB": 10}, 11000)
    d = lp.build_plan({"sell": ["AAA"], "buy": ["BBB"]}, {}, acct, lp.BudgetContext(1000, 0), cfg)
    sell, buy = st.accept_plan(d, activation_id=1, snapshot_id=1, signal_date="20240105",
                               trade_date="20240108", expiry_date="20240108",
                               decision_hash=d.fingerprint()).orders
    kw = dict(date="20240108", source="broker")
    st.record_submission(sell.client_order_id)
    st.record_fill(sell.client_order_id, quantity=400, price=10, trade_id="sell1", **kw)
    assert lp.gate_order(st, buy.client_order_id).quantity == 100
    st.record_submission(buy.client_order_id)
    st.record_fill(buy.client_order_id, quantity=100, price=buy_price, fee_commission=buy_fee,
                   trade_id="buy1", **kw)
    # 现金预留1000 + 分配回款400 - 已买1000 = 400，不足一手
    g = lp.gate_order(st, buy.client_order_id)
    assert not g.allowed and g.quantity == 0
    st.record_fill(sell.client_order_id, quantity=600, price=10, trade_id="sell2", **kw)
    assert lp.gate_order(st, buy.client_order_id).quantity == final_qty
