"""Offline end-to-end drill for live V2 ledger CLI using repository fixtures."""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pandas as pd
import yaml

HERE = Path(__file__).resolve().parent
FIXTURES, STRATEGY = str(HERE.parent / "tests/fixtures"), (
    "strategies/examples/rolling_ranker/config.yaml")
D1, D2 = "20240603", "20240604"

def cli(db, *args):
    args = [str(a) for a in args]
    proc = subprocess.run([sys.executable, str(HERE / "live.py"), args[0], str(db), *args[1:]],
                          capture_output=True, text=True, cwd=HERE.parent)
    try:
        return proc.returncode, json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise AssertionError(f"non-JSON {args}: {proc.stdout[:500]} {proc.stderr[:500]}") from None
def _yaml(path: Path, data: dict) -> str:
    path.write_text(yaml.safe_dump(data, allow_unicode=True), "utf-8")
    return str(path)
def close_of(symbol: str, date: str) -> float:
    bars = pd.read_parquet(Path(FIXTURES) / "bars.parquet")
    row = bars[(bars.symbol == symbol) & (bars.trade_date == date)]
    assert not row.empty, f"fixtures 缺 {symbol}@{date}"
    return float(row.iloc[0]["close"])
def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="ddup_live_e2e_"))
    db, fx = str(work / "drill.duckdb"), ("--fixtures-dir", FIXTURES)
    print(f"[workdir] {work}")
    def run(exp_rc: int, *args):
        rc, out = cli(db, *args)
        assert rc == exp_rc, (args, rc, out)
        return out
    assert run(0, "init", "--account-id", "drill", "--broker", "sim")["ok"]
    s1 = _yaml(work / "s1.yaml", {"date": D1, "cash": 100000,
               "holdings": [{"symbol": "000001.SZ", "shares": 1000, "available": 1000}]})
    assert run(0, "import", s1)["snapshot"]["action"] == "opening_confirmed"
    assert run(0, "status", "--json")["confirmed"]["cash_balance"] == 100000
    anc = _yaml(work / "a.yaml", {"anchors": {"000001.SZ": {"entry_date": "20240506",
                "entry_price": 10.0}}})
    assert run(0, "activate", "--date", D1, "--yaml", STRATEGY, "--anchors", anc, *fx)["ok"]
    assert run(0, "preview", "--date", D1, "--json", *fx)["decision_hash"]
    order = next(o for o in run(0, "accept", "--date", D1, *fx)["orders"] if o["kind"] == "BUY")
    oid, qty = order["client_order_id"], order["planned_qty"]
    assert run(1, "fill", "--order", oid, "--date", D2, "--qty", qty, "--price", 1.0)[
        "code"] == "state"
    assert run(0, "submit", "--order", oid)["status"] == "submitted"
    assert run(0, "fill", "--order", oid, "--date", D2, "--qty", qty,
               "--price", close_of(order["symbol"], D2), "--commission", 5.0)["status"] == "filled"
    proj = run(0, "status", "--json")["projection"]
    s2 = _yaml(work / "s2.yaml", {"date": D2, "cash": round(proj["cash"], 2), "holdings": [
        {"symbol": s, "shares": n} for s, n in sorted(proj["holdings"].items())]})
    assert run(0, "import", s2)["snapshot"]["action"] == "imported_confirmed"
    assert run(0, "preview", "--date", D2, "--json", *fx)["decision_hash"]
    assert run(0, "expire", "--as-of", "20240701")["expired"]
    st = run(0, "status", "--with-session", "--json", *fx)
    assert st["activation"]["strategy"] and st["outstanding_reserved"] == 0.0, st
    print("\n=== 实盘 V2 离线演练通过 ===")
    if "--keep" not in sys.argv:
        shutil.rmtree(work, ignore_errors=True)
    return 0

if __name__ == "__main__":
    sys.exit(main())
