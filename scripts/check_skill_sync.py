#!/usr/bin/env python3
"""Check project skills and canonical documentation against executable facts."""
from __future__ import annotations

import ast
import contextlib
import re
import sys
from pathlib import Path
from urllib.parse import unquote

import yaml

ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR, DOCS_DIR, SCRIPTS_DIR = ROOT / ".agents/skills", ROOT / "docs", ROOT / "scripts"
EXPECTED_SKILLS = {
    "ddup-backtest-analysis", "ddup-experiment-design", "ddup-factor-research", "ddup-live-ops",
    "ddup-ml-research", "ddup-research-loop", "ddup-review-gate", "ddup-strategy-craft",
}
_DOCS = ("backend_guide.md", "factor_library.md", "factor_research.md", "strategy_guide.md",
         "strategy_patterns.md", "cli_and_research.md", "results_analysis.md", "ml_guide.md",
         "live_guide.md", "development.md", "review_protocol.md")
_FLAG_RE = re.compile(r"(?<![\w-])--([a-z0-9][a-z0-9-]*)")

def _load_skills() -> dict[str, str]:
    return {p.parent.name: p.read_text("utf-8") for p in sorted(SKILLS_DIR.glob("*/SKILL.md"))}
def _doc(name: str) -> str: return (DOCS_DIR / name).read_text("utf-8")
def _without_fences(text: str) -> str: return re.sub(r"```.*?```", "", text, flags=re.S)
def _section(text: str, anchor: str, next_anchor: str | None = None) -> str:
    if (s := text.find(tag := f'<a id="{anchor}"></a>')) < 0:
        return ""
    e = text.find(f'<a id="{next_anchor}"></a>', s := s + len(tag)) if next_anchor else -1
    return text[s:] if e < 0 else text[s:e]
def _first_table_tokens(section: str) -> set[str]:
    return next((set(re.findall(r"^\|\s*`([A-Za-z_][A-Za-z0-9_]*)`\s*\|", b, re.M))
                 for b in re.split(r"\n\s*\n", section)
                 if re.search(r"^\|\s*[^|\n]+\s*\|", b, re.M)), set())
def _cli_flags() -> set[str]:
    return {"help", "version"}.union(
        *(re.findall(r"[\"']--([a-z0-9][a-z0-9-]*)[\"']", s.read_text("utf-8"))
          for s in SCRIPTS_DIR.glob("*.py")))
def _check_table(name: str, anchor: str, next_a: str | None, code: set[str],
                 label: str, errors: list[str], split_on: str | None = None) -> None:
    sec = _section(_doc(name), anchor, next_a)
    doc = _first_table_tokens(sec.split(split_on, 1)[0] if split_on else sec)
    if (p := doc - code) or (m := code - doc):
        errors.append(f"{label}: phantom={sorted(p)} missing={sorted(m)}")
def _parse_literal(token: str) -> object:
    if (val := token.strip().strip("`")) in {"", "—", "自动推导"}:
        return None
    for fn in (ast.literal_eval, float):
        with contextlib.suppress(ValueError, TypeError, SyntaxError):
            return fn(val)
    return val
def _engine_defaults() -> dict[str, object]:
    from btcore import constants as c
    out: dict[str, object] = {}
    for n in ast.walk(ast.parse((ROOT / "btcore/engine.py").read_text("utf-8"))):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get"
                and getattr(n.func.value, "id", None) == "config" and len(n.args) >= 2
                and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str)):
            with contextlib.suppress(ValueError, TypeError):
                out[n.args[0].value] = ast.literal_eval(n.args[1])
    return {**out, "commission_rate": c.COMMISSION_RATE, "min_commission": c.MIN_COMMISSION,
            "stamp_tax_rate": c.STAMP_TAX_RATE, "transfer_fee_rate": c.TRANSFER_FEE_RATE}
def _markdown_anchors(text: str) -> set[str]:
    clean = _without_fences(text)
    anchors = set(re.findall(r'<a\s+id=["\']([^"\']+)["\']', clean))
    for h in re.findall(r"^#{1,6}\s+(.+)$", clean, re.M):
        head = re.sub(r"[`*~]|<[^>]+>", "", h).strip().lower()
        slug = "".join(c if c.isalnum() or c in "-_" else "-" if c.isspace() else "" for c in head)
        anchors.add(re.sub(r"-+", "-", slug).strip("-"))
    return anchors

def check_skill_inventory(skills: dict[str, str], errors: list[str]) -> None:
    errors += [f"skills: {lbl}任务入口 {sorted(diff)}" for lbl, diff in (
        ("缺少", EXPECTED_SKILLS - set(skills)), ("出现未登记", set(skills) - EXPECTED_SKILLS))
        if diff]
    for name, text in skills.items():
        if not text.startswith("---\n"):
            errors.append(f"{name}: SKILL.md 缺少 YAML frontmatter")
            continue
        try:
            m = yaml.safe_load(text.split("---", 2)[1]) or {}
        except (ValueError, yaml.YAMLError) as exc:
            errors.append(f"{name}: frontmatter 无法解析: {exc}")
            continue
        desc = m.get("description")
        errors += [msg for c, msg in (
            (m.get("name") != name, f"{name}: frontmatter name={m.get('name')!r} 与目录不一致"),
            (not isinstance(desc, str) or len(desc.strip()) < 20,
             f"{name}: description 缺失或过短")) if c]
def check_cli_flags(skills: dict[str, str], errors: list[str]) -> None:
    valid = _cli_flags()
    errors += [f"{n}: --{f} 不存在于任何 scripts/*.py 的 argparse"
               for n, txt in skills.items() for f in sorted(set(_FLAG_RE.findall(txt)) - valid)]
def check_doc_cli_flags(errors: list[str]) -> None:
    valid, srcs = _cli_flags(), (ROOT / "README.md", ROOT / "AGENTS.md", ROOT / "ARCHITECTURE.md",
                                 *(DOCS_DIR / n for n in _DOCS))
    errors += [f"{s.relative_to(ROOT)}: --{f} 不存在于项目 CLI argparse" for s in srcs
               for ln in s.read_text("utf-8").replace("\\\n", " ").splitlines()
               if "scripts/" in ln for f in set(_FLAG_RE.findall(ln)) - valid]
def check_factor_ops(errors: list[str]) -> None:
    from btcore.factors.ops import OP_NAMES
    _check_table("factor_library.md", "operators", None, set(OP_NAMES), "factor_library", errors)
def check_select_keys(errors: list[str]) -> None:
    from btcore.engine import _SELECT_KEYS
    _check_table("strategy_guide.md", "select", None, set(_SELECT_KEYS),
                 "strategy_guide select", errors, "### `calc_conditions")
def check_filter_rules(errors: list[str]) -> None:
    from btcore.strategy_loader import _KNOWN_FILTER_KEYS
    _check_table("strategy_guide.md", "filters", "condition-config", set(_KNOWN_FILTER_KEYS),
                 "strategy_guide filter_rules", errors)
def check_condition_keys(errors: list[str]) -> None:
    from btcore.strategy_loader import _CONDITION_KEYS
    sec = _section(_doc("strategy_guide.md"), "condition-config", "conditions")
    flat = {a or b for a, b in re.findall(r"`([A-Za-z_][A-Za-z0-9_]*)`|^\s*([a-z_]+):", sec, re.M)}
    if missing := set(_CONDITION_KEYS) - flat:
        errors.append(f"strategy_guide conditions: 未记录 {sorted(missing)}")
def check_config_defaults(errors: list[str]) -> None:
    sec = _section(_doc("strategy_guide.md"), "config", "factors")
    doc = {k: _parse_literal(v) for k, v in re.findall(
        r"^\|\s*`([A-Za-z_][A-Za-z0-9_]*)`\s*\|\s*[^|]+\|\s*([^|]+?)\s*\|", sec, re.M)}
    errors += [f"strategy_guide config: 未记录引擎键 {k}" if k not in doc
               else f"strategy_guide config {k}: doc={doc[k]!r} engine={exp!r}"
               for k, exp in sorted(_engine_defaults().items())
               if k not in doc or (doc[k] is not None and doc[k] != exp)]
def check_ml_contract(errors: list[str]) -> None:
    from btcore.ml.spec import META_VERSION, SUPPORTED_STATE_FEATURES
    txt = _doc("ml_guide.md")
    if f"META_VERSION == {META_VERSION}" not in txt:
        errors.append(f"ml_guide: 未写明 META_VERSION == {META_VERSION}")
    errors += [f"ml_guide: META_VERSION == {v} 与代码 {META_VERSION} 冲突"
               for v in set(re.findall(r"META_VERSION == (\d+)", txt)) - {str(META_VERSION)}]
    errors += [f"ml_guide: 未记录账户态特征 {f}"
               for f in sorted(SUPPORTED_STATE_FEATURES) if f not in txt]
def check_factor_arithmetic(errors: list[str]) -> None:
    sec = _section(_doc("factor_library.md"), "boolean-score", "operators")
    errors += [m for s, m in (("* 1" not in sec, "factor_library: 布尔计分示例未显式使用 `* 1`"),
               ("布尔值可直接相加" in sec, "factor_library: 仍宣称布尔值可直接相加")) if s]
def check_local_links(errors: list[str]) -> None:
    files = (ROOT / "README.md", ROOT / "AGENTS.md", ROOT / "ARCHITECTURE.md",
             *sorted(DOCS_DIR.rglob("*.md")), *sorted(SKILLS_DIR.glob("*/SKILL.md")))
    cache: dict[Path, set[str]] = {}
    for src in (p for p in files if p.is_file()):
        for raw in re.findall(r"\[[^\]]+\]\(([^)]+)\)", _without_fences(src.read_text("utf-8"))):
            t = raw.strip().strip("<>") if raw.strip().startswith("<") else raw.strip()
            if not t or t.startswith(("http://", "https://", "mailto:")):
                continue
            part, _, frag = unquote(t).partition("#")
            dest, rel = ((src.parent / part).resolve() if part else src), src.relative_to(ROOT)
            if not dest.is_relative_to(ROOT):
                errors.append(f"{rel}: 链接越出项目 {raw}")
            elif not dest.exists():
                errors.append(f"{rel}: 链接目标不存在 {raw}")
            elif frag and dest.suffix == ".md" and frag not in cache.setdefault(
                    dest, _markdown_anchors(dest.read_text("utf-8"))):
                errors.append(f"{rel}: 目标缺少锚点 #{frag} ({raw})")

def main() -> int:
    if not SKILLS_DIR.is_dir() or not (skills := _load_skills()):
        print(f"跳过：{SKILLS_DIR} 不存在或无项目 skill")
        return 0
    errors: list[str] = []
    check_skill_inventory(skills, errors)
    check_cli_flags(skills, errors)
    for fn in (check_doc_cli_flags, check_factor_ops, check_select_keys, check_filter_rules,
               check_condition_keys, check_config_defaults, check_ml_contract,
               check_factor_arithmetic, check_local_links):
        fn(errors)
    print("文档、skill 与代码漂移：\n" + "\n".join(f"  - {e}" for e in errors)
          if errors else f"OK：{len(skills)} 个 skill、代码契约与本地链接一致")
    return 1 if errors else 0

if __name__ == "__main__":
    sys.exit(main())
