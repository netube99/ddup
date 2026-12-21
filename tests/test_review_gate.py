"""审查门禁测试 — findings 验收、backlog 归并、收敛判据与 done-bar。"""

from datetime import date, timedelta

import pytest
import yaml

from scripts import review_gate as rg


def _item(fid="T-001", sev="P2", **kw):
    return {"id": fid, "severity": sev, "rule": "AGENTS.md 设计契约: 价格体系",
            "file": "btcore/types.py", "line": 1, "note": "现象与证据", **kw}


def _w(tmp_path, name, items, fdate="2026-08-06"):
    (p := tmp_path / name).write_text(
        yaml.safe_dump({"meta": {"date": fdate}, "findings": items}, allow_unicode=True), "utf-8")
    return p


def _run(tmp_path, *argv):
    return rg.main([*argv, "--backlog", str(tmp_path / "b.yaml")])


def _load(tmp_path):
    return yaml.safe_load((tmp_path / "b.yaml").read_text("utf-8"))


def test_lifecycle_merge_block_close_reopen_waive_upgrade(tmp_path, capsys):
    def r(*a):
        return _run(tmp_path, *a)

    assert r("check", str(_w(tmp_path, "f.yaml", [_item("F-EMA-01"), _item("A-02", "P3")]))) == 0
    assert "PASS" in capsys.readouterr().out
    assert {i["id"] for i in _load(tmp_path)["open"]} == {"F-EMA-01", "A-02"}

    f1 = _w(tmp_path, "f1.yaml", [_item("A-01", "P1")])
    assert r("check", str(f1)) == 1 and "FAIL" in capsys.readouterr().out
    assert r("close", "A-01") == 0
    assert r("check", str(f1)) == 0 and "CONVERGED" in capsys.readouterr().out
    assert [i["id"] for i in _load(tmp_path)["open"]] == ["F-EMA-01", "A-02"]

    assert r("check", str(_w(tmp_path, "fb1.yaml", [_item("B-01", "P2")]))) == 0
    assert r("close", "B-01") == 0
    fb2 = _w(tmp_path, "fb2.yaml", [_item("B-01", "P1")])
    assert r("check", str(fb2)) == 1 and "B-01" in {i["id"] for i in _load(tmp_path)["open"]}
    assert r("close", "B-01", "--waive", "用户决策：暂不修") == 0 and r("check", str(fb2)) == 0
    b = [i for i in _load(tmp_path)["closed"] if i["id"] == "B-01"][-1]
    assert b["waived"] == "用户决策：暂不修"

    f3 = _w(tmp_path, "f3.yaml", [_item("C-01", "P2")])
    assert r("check", str(f3)) == 0 and "CONVERGED" in capsys.readouterr().out
    opened = next(i["opened"] for i in _load(tmp_path)["open"] if i["id"] == "C-01")
    assert r("check", str(_w(tmp_path, "f3.yaml", [_item("C-01", "P1")]))) == 1
    c = next(i for i in _load(tmp_path)["open"] if i["id"] == "C-01")
    assert c["opened"] == opened and c["severity"] == "P1"


@pytest.mark.parametrize("items", [
    [_item(rule="")], [_item(sev="P5")], [_item(line=0)],
    [_item(fid="没有连字符")], [_item("A-01"), _item("A-01")],
], ids=["empty_rule", "unknown_sev", "bad_line", "bad_id", "dup_id"])
def test_invalid_findings_rejected(tmp_path, items):
    assert _run(tmp_path, "check", str(_w(tmp_path, "f.yaml", items))) == 2
    assert not (tmp_path / "b.yaml").exists()


def test_missing_close_unknown_cooldown_and_done(tmp_path, monkeypatch, capsys):
    assert _run(tmp_path, "check", str(tmp_path / "nope.yaml")) == 2
    assert _run(tmp_path, "close", "NOPE-01") == 2 and _run(tmp_path, "done") == 0
    out = capsys.readouterr().out
    assert "测试未执行" in out and "完整 done-bar" in out
    (bl := tmp_path / "b.yaml").write_text(yaml.safe_dump(
        {"meta": {"last_full_audit": (date.today() - timedelta(days=3)).isoformat()}},
        allow_unicode=True), "utf-8")
    before, fe = bl.read_bytes(), _w(tmp_path, "fe.yaml", [])
    assert _run(tmp_path, "check", str(fe), "--scope", "full") == 2
    assert "冷却期" in capsys.readouterr().out and bl.read_bytes() == before
    assert _run(tmp_path, "check", str(fe), "--scope", "diff") == 0
    assert _run(tmp_path, "check", str(_w(tmp_path, "blk.yaml", [_item("Z-01", "P1")]))) == 1
    monkeypatch.setattr(rg.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应执行")))
    assert _run(tmp_path, "done", "--full") == 1 and "done-bar FAIL" in capsys.readouterr().out
