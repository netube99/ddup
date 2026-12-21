"""实盘 V2 CLI 集成测试 — 每日闭环与错误通道（docs/live_redesign.md §6）。"""

import json

import duckdb
import pytest
import yaml

import scripts.live as live_cli
from research.live_account import AccountLedger
from research.live_plan import PlanStore

F = ("--fixtures-dir", "tests/fixtures")
STRAT = "strategies/examples/rolling_ranker/config.yaml"
APPROX = pytest.approx


def _h(shares, avail=None, sym="000001.SZ"):
    return {"symbol": sym, "shares": shares, **({"available": avail} if avail is not None else {})}


H1 = [_h(1000, 1000)]


def cli(capsys, *argv):
    rc = live_cli.main([str(a) for a in argv])
    out = capsys.readouterr().out
    assert out.strip().startswith("{"), f"non-JSON output: {out[:200]}"
    return rc, json.loads(out)


def _wy(tmp_path, name, payload):
    p = tmp_path / name
    p.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return str(p)


def _imp(tmp_path, capsys, db, date="20240603", cash=10000, holdings=(), **kw):
    pl = {"date": date, "cash": cash, "holdings": list(holdings),
          **{k: v for k, v in kw.items() if v}}
    return cli(capsys, "import", db, _wy(tmp_path, f"stmt_{date}.yaml", pl))


def _st(capsys, db, *extra):
    return cli(capsys, "status", db, "--json", *extra)[1]


def _fills(db, **kw):
    with AccountLedger.open(db) as led:
        return led.fills(**kw)


def _act(tmp_path, capsys, db):
    _imp(tmp_path, capsys, db, cash=100000, holdings=H1)
    anc = _wy(tmp_path, "anchors.yaml", {"anchors": {
        "000001.SZ": {"entry_date": "20240506", "entry_price": 10.0}}})
    rc, out = cli(capsys, "activate", db, "--date", "20240603",
                  "--yaml", STRAT, "--anchors", anc, *F)
    assert rc == 0 and out["ok"]


def _buy(tmp_path, capsys, db):
    _act(tmp_path, capsys, db)
    rc, plan = cli(capsys, "accept", db, "--date", "20240603", *F)
    assert rc == 0 and plan["ok"]
    o = next(x for x in plan["orders"] if x["kind"] == "BUY")
    return plan, o, o["client_order_id"]


@pytest.fixture()
def db(tmp_path, capsys):
    path = str(tmp_path / "main.duckdb")
    live_cli.main(["init", path, "--account-id", "main", "--broker", "test"])
    capsys.readouterr()
    return path


class TestAccountCli:
    def test_init_duplicate_refused_and_missing_status_errors(self, tmp_path, capsys):
        p, miss = str(tmp_path / "a.duckdb"), tmp_path / "missing.duckdb"
        assert cli(capsys, "init", p, "--account-id", "a")[0] == 0
        rc, out = cli(capsys, "init", p, "--account-id", "a")
        assert rc == 1 and not out["ok"] and out["code"] == "conflict"
        assert not miss.exists() and cli(capsys, "status", str(miss))[1]["code"] == "not_found"

    def test_import_confirm_idempotent_and_status(self, tmp_path, capsys, db):
        rc, out = _imp(tmp_path, capsys, db, cash=100000, holdings=H1)
        st = _st(capsys, db)
        assert rc == 0 and out["ok"] and out["snapshot"]["action"] == "opening_confirmed"
        assert st["confirmed"]["as_of"] == "20240603" and st["pending_candidates"] == []
        assert st["confirmed"]["cash_balance"] == st["projection"]["cash"] == 100000
        rc2, s2 = _imp(tmp_path, capsys, db, cash=100000, holdings=H1)
        assert rc2 == 0 and s2["snapshot"]["action"] == "idempotent_noop"
        with AccountLedger.open(db) as led:
            assert led.status().counts["snapshots"] == 1

    def test_identical_fills_and_default_date(self, tmp_path, capsys, db):
        row = {"symbol": "000001.SZ", "side": "BUY", "quantity": 100, "price": 10.0}
        rc, out = _imp(tmp_path, capsys, db, cash=2000, holdings=[_h(200)],
                       fills=[{**row, "trade_id": "T1"}, {**row, "trade_id": "T2"}],
                       cash_flows=[{"category": "deposit", "amount": 1000}])
        assert rc == 0 and out["fills"]["appended"] == 2
        assert _imp(tmp_path, capsys, db, date="20240604", cash=3100, holdings=[_h(100, 100)],
                    fills=[{"symbol": "000001.SZ", "side": "SELL", "quantity": 100,
                            "price": 11.0, "trade_id": "S1"}])[0] == 0
        fs = _fills(db)
        assert [(f.trade_id, f.date) for f in fs] == [
            ("T1", "20240603"), ("T2", "20240603"), ("S1", "20240604")]
        assert all(f.quantity == 100 for f in fs)

    def test_deposit_is_not_investment_pnl(self, tmp_path, capsys, db):
        _imp(tmp_path, capsys, db)
        assert cli(capsys, "cashflow", db, "--category", "deposit", "--amount", "1000",
                   "--date", "20240604")[0] == 0
        rc, out = _imp(tmp_path, capsys, db, date="20240604", cash=11000)
        assert rc == 0 and out["snapshot"]["action"] == "imported_confirmed"
        with AccountLedger.open(db) as led:
            pnl = led.investment_pnl()
            assert pnl.complete and pnl.investment_pnl == APPROX(0.0)
            assert led.projection().cash == APPROX(11000.0)

    def test_candidate_diff_and_takeover(self, tmp_path, capsys, db):
        _imp(tmp_path, capsys, db)
        rc, out = _imp(tmp_path, capsys, db, date="20240606", cash=10500)
        assert rc == 0 and out["snapshot"]["action"] == "stored_candidate"
        assert out["pending_diffs"]["cash"]["delta"] == APPROX(500.0)
        sid = _st(capsys, db)["pending_candidates"][0]["snapshot_id"]
        assert not cli(capsys, "confirm", db, "--snapshot", sid)[1]["confirmed"]
        assert cli(capsys, "cashflow", db, "--category", "dividend", "--amount", "500",
                   "--date", "20240606")[0] == 0
        assert cli(capsys, "confirm", db, "--snapshot", sid)[1]["confirmed"]
        st = _st(capsys, db)
        assert st["confirmed"]["cash_balance"] == 10500 and st["pending_candidates"] == []
        out2 = _imp(tmp_path, capsys, db, date="20240607", cash=10500, holdings=[_h(300, 300)])[1]
        assert out2["snapshot"]["action"] == "stored_candidate"
        rc2, tk = cli(capsys, "confirm", db, "--snapshot", out2["snapshot"]["snapshot_id"],
                      "--takeover", "--reason", "转入持仓")
        assert rc2 == 0 and tk["action"] == "takeover_confirmed"
        with AccountLedger.open(db) as led:
            pnl = led.investment_pnl(closing_prices={"000001.SZ": 10.0})
            assert not pnl.complete and any("takeover_gap" in r for r in pnl.reasons)
            assert PlanStore.attach(led).budget_context().blocked_reason is None

    def test_policy_managed_requires_anchor(self, tmp_path, capsys, db):
        _imp(tmp_path, capsys, db, holdings=[_h(500, 500)])
        rc, out = cli(capsys, "policy", db, "--symbol", "000001.SZ", "--policy", "managed")
        assert rc == 2 and not out["ok"]
        base = ("policy", db, "--symbol", "000001.SZ")
        assert cli(capsys, *base, "--policy", "managed", "--anchor-date", "20240520",
                   "--anchor-price", "9.8", "--reason", "接管")[1]["policy"] == "managed"
        assert cli(capsys, *base, "--policy", "exit_only", "--reason", "退出")[1][
            "policy"] == "exit_only"
        assert _st(capsys, db)["policies"]["000001.SZ"] == "exit_only"


class TestSessionAndErrorsCli:
    def test_activate_preview_accept_and_sync_idempotent(self, tmp_path, capsys, db):
        _act(tmp_path, capsys, db)
        rc, pv = cli(capsys, "preview", db, "--date", "20240603", "--json", *F)
        assert rc == 0 and pv["ok"] and pv["decision_hash"] and pv["instruction_sheet"]
        assert pv["trade_date"] == "20240604"
        rc, plan = cli(capsys, "accept", db, "--date", "20240603", *F)
        assert rc == 0 and plan["ok"] and plan["orders"]
        assert cli(capsys, "accept", db, "--date", "20240603", *F)[1]["code"] == "conflict"
        st = _st(capsys, db, "--with-session", *F)
        assert st["outstanding_reserved"] > 0 and st["activation"]["strategy"]
        assert {p["plan_id"] for p in cli(capsys, "plans", db)[1]["plans"]} == {plan["plan_id"]}
        _imp(tmp_path, capsys, db, date="20240604", cash=100000, holdings=H1)
        rc2, again = cli(capsys, "accept", db, "--date", "20240603", *F)
        assert rc2 == 0 and again["plan_id"] == plan["plan_id"]
        with AccountLedger.open(db) as led:
            assert len(PlanStore.attach(led).plans()) == 1

    def test_skip_records_reason_and_conflicts_with_accept(self, tmp_path, capsys, db):
        _act(tmp_path, capsys, db)
        args = ("skip", db, "--date", "20240603", "--reason", "不调仓", *F)
        assert cli(capsys, *args)[1]["status"] == "skipped"
        rc, out = cli(capsys, *args)
        assert rc == 0 and out["plan_id"]
        assert cli(capsys, "accept", db, "--date", "20240603", *F)[1]["code"] == "conflict"

    def test_execution_lifecycle_via_cli(self, tmp_path, capsys, db):
        plan, o, oid = _buy(tmp_path, capsys, db)
        fa = ("fill", db, "--order", oid, "--date", "20240604", "--price", o["ref_price"])
        half = o["planned_qty"] // 2 // 100 * 100
        assert cli(capsys, *fa, "--qty", o["planned_qty"])[0] == 1
        assert cli(capsys, "submit", db, "--order", oid)[1]["status"] == "submitted"
        assert cli(capsys, *fa, "--qty", half)[1]["status"] == "partial"
        rc, out = cli(capsys, *fa, "--qty", o["planned_qty"])
        assert rc == 1 and "超计划" in out["message"]
        rc, out = cli(capsys, "cancel-order", db, "--order", oid, "--reason", "撤单")
        assert rc == 0 and out["status"] == "cancelled" and out["filled_qty"] == half
        orders = cli(capsys, "orders", db, "--plan", plan["plan_id"])[1]["orders"]
        assert next(x for x in orders if x["client_order_id"] == oid)["budget_reserved"] == 0.0
        with AccountLedger.open(db) as led:
            st, linked = PlanStore.attach(led), led.fills(plan_id=plan["plan_id"])
            others = sum(x.budget_reserved for x in st.orders() if x.client_order_id != oid)
            assert st.outstanding_reserved() == APPROX(others)
            assert len(linked) == 1 and linked[0].quantity == half

    def test_unknown_requires_resolve_no_blind_resubmit(self, tmp_path, capsys, db):
        _, o, oid = _buy(tmp_path, capsys, db)
        cli(capsys, "submit", db, "--order", oid)
        unk = cli(capsys, "unknown", db, "--order", oid, "--note", "超时")[1]
        assert unk["status"] == "unknown" and cli(capsys, "submit", db, "--order", oid)[0] == 1
        fy = _wy(tmp_path, "fills.yaml", {"fills": [
            {"quantity": o["planned_qty"], "price": o["ref_price"], "date": "20240604"}]})
        rc, out = cli(capsys, "resolve", db, "--order", oid, "--status", "filled", "--fills", fy)
        assert rc == 0 and out["status"] == "filled" and out["filled_qty"] == o["planned_qty"]

    def test_preview_human_table_and_trial(self, tmp_path, capsys, db):
        _act(tmp_path, capsys, db)
        assert live_cli.main(["preview", db, "--date", "20240603", *F]) == 0
        out = capsys.readouterr().out
        assert "信号日 20240603" in out and "操作单" in out
        rc, tr = cli(capsys, "preview", db, "--date", "20240603", "--json", "--trial-yaml",
                     STRAT, *F)
        assert rc == 0 and tr["is_trial"] is True

    def test_import_fills_csv_and_duplicate_report(self, tmp_path, capsys, db):
        _imp(tmp_path, capsys, db, cash=5000, holdings=[_h(200, 200)])
        p, hdr = tmp_path / "f.csv", "trade_id,date,symbol,side,quantity,price,fee_commission\n"
        imf = ("import-fills", db, str(p), "--date", "20240604")
        p.write_text(hdr + "T1,,000001.SZ,SELL,100,11.0,1.0\nT2,20240604,000001.SZ,SELL,0,,\n")
        assert cli(capsys, *imf)[1]["code"] == "validation"
        p.write_text(hdr + "T1,,000001.SZ,SELL,100,11.0,1.0\n"
                     "T2,20240605,000001.SZ,SELL,50,11.5,.5\n")
        rc, out = cli(capsys, *imf)
        assert rc == 0 and out["appended"] == 2
        assert [(f.trade_id, f.date) for f in _fills(db)] == [
            ("T1", "20240604"), ("T2", "20240605")]
        rc, out = cli(capsys, *imf)
        assert rc == 0 and (out["appended"], out["skipped"]) == (0, 2)

    def test_duplicate_fill_and_cancel_plan_reaccept(self, tmp_path, capsys, db):
        plan, o, oid = _buy(tmp_path, capsys, db)
        cli(capsys, "submit", db, "--order", oid)
        args = ("fill", db, "--order", oid, "--date", "20240604", "--qty", o["planned_qty"],
                "--price", o["ref_price"], "--trade-id", "B1")
        r1, r2 = cli(capsys, *args), cli(capsys, *args)
        assert (r1[0], r1[1]["status"]) == (r2[0], r2[1]["status"]) == (0, "filled")
        assert len(_fills(db, plan_id=plan["plan_id"])) == 1
        db2 = str(tmp_path / "cancel.duckdb")
        cli(capsys, "init", db2, "--account-id", "c", "--broker", "test")
        p2, _, _ = _buy(tmp_path, capsys, db2)
        assert cli(capsys, "cancel-plan", db2, "--plan", p2["plan_id"], "--reason", "改")[0] == 0
        rc, out = cli(capsys, "accept", db2, "--date", "20240603", *F)
        assert rc == 1 and out["code"] == "state" and "不能重建" in out["message"]

    def test_error_channels(self, tmp_path, capsys, db):
        bad = _wy(tmp_path, "bad.yaml", {"date": "20240603", "cash": 100,
                                         "holdings": [{"symbol": "X"}]})
        for erc, ecode, argv in (
            (2, "validation", ("import", db, str(tmp_path / "nope.yaml"))),
            (1, "validation", ("import", db, bad)),
            (2, "validation", ("activate", db, "--date", "20240603", "--yaml", "no/such.yaml", *F)),
            (1, "state", ("preview", db, "--json", *F))):
            rc, out = cli(capsys, *argv)
            assert rc == erc and out["code"] == ecode
        old = str(tmp_path / "v1.duckdb")
        with duckdb.connect(old) as conn:
            conn.execute("CREATE TABLE ledger_meta (key VARCHAR, value VARCHAR);"
                         "INSERT INTO ledger_meta VALUES ('schema_version','1'),"
                         "('initial_capital','1000')")
        assert cli(capsys, "status", old, "--json")[1]["code"] == "schema"
