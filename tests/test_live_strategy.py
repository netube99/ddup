"""实盘 V2 策略会话测试（docs/live_redesign.md §4）。"""

import pandas as pd
import pytest

from btcore.backend import DataBackend
from btcore.provider import DataProvider
from btcore.strategy import Strategy
from research.live_account import AccountLedger
from research.live_plan import KIND_BUY, PlanStateError
from research.live_strategy import SessionStateError, SessionValidationError, StrategySession

DAYS = [d.strftime("%Y%m%d") for d in pd.bdate_range("20240603", periods=10)]
BASE = {"000001.SZ": {d: round(10.0 + 0.1 * i, 2) for i, d in enumerate(DAYS)},
        "600000.SH": {d: 20.0 for d in DAYS}, "300750.SZ": {d: 50.0 for d in DAYS}}
ANCHOR = {"000001.SZ": {"entry_date": "20240530", "entry_price": 9.5}}
APPROX = pytest.approx


def _h(sym: str, n: int) -> dict:
    return {"symbol": sym, "shares": n, "available": n}


class MiniBackend(DataBackend):
    def __init__(self, prices=None, gap_days=(), dividends=None):
        self.prices = {s: dict(p) for s, p in (prices or BASE).items()}
        self.gap_days, self.dividends = set(gap_days), dict(dividends or {})

    def get_calendar(self, start, end):
        return [d for d in DAYS if start <= d <= end]

    def get_dividends_on_date(self, date_str):
        return self.dividends.get(date_str, {})

    def query_bars(self, symbols, start, end, columns=None):
        cols = ["trade_date", "symbol", "open", "high", "low", "close",
                "vol", "adj_factor", "pre_close", "up_limit", "down_limit"]
        rows = [(d, s, p, p, p, p, 1e4, 1.0, p, round(p * 1.1, 2), round(p * 0.9, 2))
                for d in DAYS if start <= d <= end and d not in self.gap_days
                for s in sorted(self.prices) if symbols is None or s in symbols
                for p in (self.prices[s][d],)]
        df = pd.DataFrame(rows, columns=cols).set_index(["trade_date", "symbol"])
        return df if columns is None else df[columns]

    def close(self):
        pass


class MiniStrategy(Strategy):
    def on_start(self, provider, first_date, end_date=None):
        super().on_start(provider, first_date, end_date)
        self.decision_days, self._interval = 0, int(self.config.get("interval", 3))

    def select(self, bars, snapshot, provider):
        self.decision_days += 1
        if not bars or (self.decision_days - 1) % self._interval != 0:
            return {"buy": [], "sell": []}
        held = set(snapshot.holdings)
        return {"buy": [s for s in ("300750.SZ", "600000.SH") if s not in held][:1], "sell": []}


def _strat(interval=3):
    return MiniStrategy({"interval": interval, "max_positions": 5, "benchmark": "",
                         "initial_capital": 120000})


def _sess(led, backend=None, strat=None, activate=False):
    s = StrategySession.open(led, DataProvider(backend or MiniBackend()),
                             strategy=strat if strat is not None else _strat())
    if activate:
        s.activate(effective_date="20240603", anchors=ANCHOR)
    return s


def _pv(s, d="20240603"):
    return s.compute_preview(signal_date=d)


@pytest.fixture()
def ledger(tmp_path):
    with AccountLedger.create(str(tmp_path / "sess.duckdb"),
                              account_id="sess-acc", broker="test") as led:
        led.import_snapshot(as_of="20240603", source="broker", import_id="s1", cash=100000,
                            holdings=[_h("000001.SZ", 1000), _h("600000.SH", 500)])
        yield led


class TestStrategySession:
    def test_activate_identity_backdate_and_supersede(self, ledger):
        s = _sess(ledger, activate=True)
        old = s.active_activation()
        assert old.effective_date == "20240603" and old.identity.name == "MiniStrategy"
        assert ledger.holding_policy("000001.SZ").policy == "managed"
        assert ledger.effective_policies()["600000.SH"] == "observe"
        s.activate(effective_date="20240604", strategy=_strat(), anchors=ANCHOR)
        with pytest.raises(SessionValidationError):
            s.activate(effective_date="20240603", strategy=_strat(), anchors=ANCHOR)
        s.activate(effective_date="20240605", strategy=_strat(5), anchors=ANCHOR)
        new, hist = s.active_activation(), {a.activation_id: a.status for a in s.activations()}
        assert new.activation_id > old.activation_id
        assert (hist[old.activation_id], hist[new.activation_id]) == ("superseded", "active")

    def test_preview_visible_readonly_and_idempotent(self, ledger):
        s = _sess(ledger, activate=True)
        v = _pv(s)
        assert v.visible_holdings == (("000001.SZ", 1000),) and v.total_value == APPROX(120000.0)
        assert [(o.symbol, o.planned_qty) for o in v.orders.orders if o.kind == KIND_BUY] == [
            ("300750.SZ", 400)]
        assert len({_pv(s).decision_hash for _ in range(3)}) == 1
        assert _pv(s, "20240604").orders.orders == () and s.plans.plans() == s.decisions() == []

    def test_accept_idempotent_and_rejects_stale_snapshot(self, ledger):
        s = _sess(ledger, activate=True)
        pv = _pv(s)
        p = s.accept(pv)
        assert p.plan_id == s.accept(pv).plan_id and len(s.plans.orders(plan_id=p.plan_id)) == 1
        assert [d["event"] for d in s.decisions()] == ["accepted"]
        ledger.import_snapshot(as_of="20240604", source="broker", import_id="s2", cash=100000,
                               holdings=[_h("000001.SZ", 1000), _h("600000.SH", 500)])
        with pytest.raises(PlanStateError):
            s.accept(pv)

    def test_restart_equivalence_and_version_drift(self, ledger):
        path, s = ledger.path, _sess(ledger, activate=True)
        before, plan = _pv(s, "20240606").decision_hash, s.accept(_pv(s))
        with pytest.raises(SessionStateError):
            _pv(_sess(ledger, strat=_strat(5)))
        ledger.close()
        with AccountLedger.open(path) as reo:
            s2 = _sess(reo)
            assert _pv(s2, "20240606").decision_hash == before
            assert s2.plans.plan(plan.plan_id).status == "active"
        with AccountLedger.open(path, read_only=True) as ro:
            assert _pv(_sess(ro)).decision_hash

    def test_trial_does_not_touch_formal_session(self, ledger):
        s = _sess(ledger, activate=True)
        tr = s.compute_trial(_strat(1), signal_date="20240603")
        assert tr.is_trial
        with pytest.raises(SessionStateError):
            s.accept(tr)
        assert s.plans.plans() == s.decisions() == []
        assert s.active_activation().identity.config["interval"] == 3

    def test_future_perturbation_and_gap_day_fill(self, ledger):
        be = MiniBackend()
        s = _sess(ledger, be, activate=True)
        before = _pv(s, "20240605").decision_hash
        for d in ("20240606", "20240607", "20240610"):
            be.prices["000001.SZ"][d], be.prices["300750.SZ"][d] = 99.99, 1.0
        be.dividends["20240607"] = {"000001.SZ": {"stk_div": 0.5, "cash_div": 1.0}}
        assert _pv(s, "20240605").decision_hash == before
        s2 = _sess(ledger, MiniBackend(gap_days={"20240605"}), activate=True)
        ledger.record_fill(date="20240605", symbol="000001.SZ", side="SELL", quantity=100,
                           price=10.2, source="manual", trade_id="gap-sell")
        assert dict(_pv(s2, "20240606").visible_holdings)["000001.SZ"] == 900

    def test_plan_bought_symbol_stays_visible_after_snapshot_advance(self, ledger):
        s = _sess(ledger, activate=True)
        oid = s.accept(_pv(s)).orders[0].client_order_id
        s.plans.record_submission(oid)
        s.plans.record_fill(oid, date="20240604", quantity=400, price=50.0,
                            source="sim", trade_id="t1")
        ledger.import_snapshot(as_of="20240604", source="broker", import_id="s2", cash=80000,
                               holdings=[_h("000001.SZ", 1000), _h("600000.SH", 500),
                                         _h("300750.SZ", 400)])
        vis = dict(_pv(s, "20240604").visible_holdings)
        assert ledger.holding_policy("300750.SZ").policy == "managed"
        assert vis["300750.SZ"] == 400 and "600000.SH" not in vis

    def test_strategy_buy_of_observe_holding_dropped_with_warning(self, ledger):
        class ObserveBuyer(MiniStrategy):
            def select(self, bars, snapshot, provider):
                return {"buy": ["600000.SH"], "sell": []}

        s = _sess(ledger, strat=ObserveBuyer({"max_positions": 5, "benchmark": ""}))
        s.activate(effective_date="20240603")
        v = _pv(s)
        assert [o for o in v.orders.orders if o.kind == KIND_BUY] == []
        assert any("observe" in w for w in v.warnings)
        assert ledger.projection().holdings["600000.SH"].shares == 500
