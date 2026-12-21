#!/usr/bin/env python3
"""Review gate CLI enforcing P0/P1 blocking and backlog convergence."""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BACKLOG = ROOT / "docs/review_backlog.yaml"
SEVERITIES, BLOCKING, COOLDOWN_DAYS, FULL_AUDIT_HINT_DAYS = ("P0", "P1", "P2", "P3"), (
    "P0", "P1"), 14, 60
_ID_RE, _DATE_RE = re.compile(r"^[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+$"), re.compile(
    r"^\d{4}-\d{2}-\d{2}$")
_FIELDS = ("severity", "rule", "file", "line", "note")
_HEADER = ("# 审查 backlog：由 scripts/review_gate.py 自动维护\n"
           "# open = 未决发现（P0/P1 阻塞）；closed = 已修复或 waive\n")

class GateError(Exception):
    """Invalid findings or backlog file (exit code 2)."""

def _out(msg: str, code: int = 2) -> int:
    print(msg)
    return code
def _days_since(iso: str) -> int:
    try:
        return (date.today() - date.fromisoformat(iso)).days
    except ValueError as exc:
        raise GateError(f"backlog meta.last_full_audit 格式非法: {iso}") from exc
def _same(a: dict, b: dict) -> bool: return all(a.get(k) == b.get(k) for k in _FIELDS)
def load_backlog(path: Path) -> dict:
    if not path.exists():
        return {"meta": {}, "open": [], "closed": []}
    data = yaml.safe_load(path.read_text("utf-8")) or {}
    if not isinstance(data, dict) or not isinstance(data.get("meta", {}), dict):
        raise GateError(f"backlog 文件 {path} 结构非法")
    for k in ("open", "closed"):
        if not isinstance(data.setdefault(k, []), list):
            raise GateError(f"backlog 文件 {path} 的 {k} 必须是列表")
    return data
def save_backlog(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_HEADER + yaml.safe_dump(data, sort_keys=False, allow_unicode=True), "utf-8")
def validate_findings(doc: dict, errors: list[str]) -> None:
    meta = doc.get("meta", {})
    if not isinstance(meta, dict) or not isinstance(d := meta.get("date"), (str, date)) or (
        isinstance(d, str) and not _DATE_RE.match(d)):
        errors.append("meta.date 缺失或非 YYYY-MM-DD")
    if not isinstance(findings := doc.get("findings"), list):
        return errors.append("findings 必须是列表")
    seen: set[str] = set()
    for i, it in enumerate(findings, 1):
        p = f"findings[{i}]"
        if not isinstance(it, dict):
            errors.append(f"{p}: 必须是映射")
            continue
        fid, fp, ln = it.get("id"), it.get("file"), it.get("line")
        bad_id = not isinstance(fid, str) or not _ID_RE.match(fid) or fid in seen
        errors += [f"{p}: {m}" for c, m in (
            (bad_id, f"id 非法或重复 ({fid!r})"),
            (it.get("severity") not in SEVERITIES, "severity 非法"),
            (not isinstance(fp, str) or Path(fp).is_absolute() or not (ROOT / fp).is_file(),
             f"file {fp!r} 不存在"),
            (not isinstance(ln, int) or isinstance(ln, bool) or ln < 1, "line 必须是正整数"),
            *((not isinstance(it.get(k), str) or not it[k].strip(), f"{k} 缺失")
              for k in ("rule", "note"))) if c]
        if not bad_id:
            seen.add(fid)
def cmd_check(args: argparse.Namespace) -> int:
    try:
        doc = yaml.safe_load(args.findings.read_text("utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        return _out(f"FAIL: findings 不可读: {exc}")
    if not isinstance(doc, dict):
        return _out("FAIL: findings 顶层必须是映射")
    validate_findings(doc, errs := [])
    if errs:
        return _out("FAIL: findings 不合法：\n" + "\n".join(f"  - {e}" for e in errs))
    bl, today = load_backlog(args.backlog), date.today().isoformat()
    last = bl["meta"].get("last_full_audit")
    if args.scope == "full" and last and _days_since(last) < COOLDOWN_DAYS:
        return _out(f"ERROR: 全量审查冷却期未过（上次 {last}）；请用 --scope diff")
    open_m, closed_m = {x["id"]: x for x in bl["open"]}, {x["id"]: x for x in bl["closed"]}
    new_items, updated, skipped = [], [], []
    for f in doc["findings"]:
        if (prev := open_m.get(fid := f["id"])) is not None:
            same = _same(prev, f)
            (skipped if same else updated).append(fid)
            if not same:
                prev.update(f)
        elif (prev := closed_m.get(fid)) and _same(prev, f):
            skipped.append(fid)
        else:
            new_items.append({**f, "opened": today})
    bl["open"].extend(new_items)
    if args.scope == "full":
        bl["meta"]["last_full_audit"] = today
    elif last and (d := _days_since(last)) > FULL_AUDIT_HINT_DAYS:
        print(f"HINT: 距上次全量审查 {d} 天，可安排 --scope full")
    save_backlog(args.backlog, bl)
    for lbl, seq in (("跳过", skipped), ("更新", updated)):
        if seq:
            print(f"{lbl} {len(seq)} 条：{', '.join(seq)}")
    if new_items:
        print(f"登记 {len(new_items)} 条新发现")
    if blocking := [x for x in bl["open"] if x["severity"] in BLOCKING]:
        return _out(f"FAIL: 未决阻塞 {len(blocking)} 条：\n" + "\n".join(
            f"  - {x['id']} [{x['severity']}] {x['file']}:{x['line']} {x['note']}"
            for x in blocking), 1)
    return _out("PASS: 未决阻塞 0 条\nCONVERGED: 已提交范围验收通过\n"
                "下一步：python scripts/review_gate.py done --full", 0)
def cmd_backlog(args: argparse.Namespace) -> int:
    bl = load_backlog(args.backlog)
    if not bl["open"] and not (args.closed and bl["closed"]):
        return _out("backlog 为空", 0)
    print(f"open {len(bl['open'])} 条：\n" + "\n".join(
        f"  - {x['id']} [{x['severity']}] {x['file']}:{x['line']} "
        f"opened={x.get('opened', '?')} — {x['note']}" for x in bl["open"]))
    if args.closed and bl["closed"]:
        print(f"closed {len(bl['closed'])} 条：\n" + "\n".join(
            f"  - {x['id']} [{x['severity']}] resolved={x.get('resolved', '?')}"
            + (f" waived: {x['waived']}" if x.get("waived") else "") + f" — {x['note']}"
            for x in bl["closed"]))
    return 0
def cmd_close(args: argparse.Namespace) -> int:
    bl = load_backlog(args.backlog)
    if (idx := next((i for i, x in enumerate(bl["open"]) if x["id"] == args.id), None)) is None:
        raise GateError(f"backlog.open 中无 {args.id}")
    item = {**bl["open"].pop(idx), "resolved": date.today().isoformat()}
    if args.waive is not None:
        if not args.waive.strip():
            raise GateError("--waive 需要写明原因")
        item["waived"] = args.waive.strip()
    bl["closed"].append(item)
    save_backlog(args.backlog, bl)
    return _out(f"OK: {args.id} 已{'waive' if args.waive else 'resolve'}", 0)
def cmd_done(args: argparse.Namespace) -> int:
    if blocking := [x["id"] for x in load_backlog(args.backlog)["open"]
                    if x["severity"] in BLOCKING]:
        return _out("done-bar FAIL: 未决阻塞 " + ", ".join(blocking), 1)
    checks = [(f"scripts/{n}", [sys.executable, str(ROOT / "scripts" / n)], 600)
              for n in ("check_anticorrupt.py", "check_skill_sync.py")]
    if args.full:
        checks.append(("pytest tests/ -q", [sys.executable, "-m", "pytest", "tests/", "-q"], 1800))
    failed = 0
    for lbl, cmd, timeout in checks:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        print(f"[{'PASS' if r.returncode == 0 else 'FAIL'}] {lbl}")
        if r.returncode != 0:
            failed += 1
            print((r.stdout + r.stderr).strip()[-2000:])
    return (_out(f"done-bar FAIL: {failed} 项失败", 1) if failed else
            _out(f"自动检查 PASS: {'全量测试通过' if args.full else '测试未执行（需 --full）'}；"
                 "此退出码不代表完整 done-bar 或实盘可用认证", 0))
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="审查门禁")
    sub, com = p.add_subparsers(dest="cmd", required=True), argparse.ArgumentParser(add_help=False)
    com.add_argument("--backlog", type=Path, default=DEFAULT_BACKLOG)
    for name, fn, arg_defs in (
        ("check", cmd_check, [("findings", {"type": Path}),
                              ("--scope", {"choices": ("full", "diff"), "default": "diff"})]),
        ("backlog", cmd_backlog, [("--closed", {"action": "store_true"})]),
        ("close", cmd_close, [("id", {}), ("--waive", {"metavar": "REASON"})]),
        ("done", cmd_done, [("--full", {"action": "store_true"})]),
    ):
        sp = sub.add_parser(name, parents=[com])
        for flag, kw in arg_defs:
            sp.add_argument(flag, **kw)
        sp.set_defaults(func=fn)
    try:
        return (args := p.parse_args(argv)).func(args)
    except GateError as exc:
        return _out(f"ERROR: {exc}")
if __name__ == "__main__":
    sys.exit(main())
